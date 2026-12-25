"""Holder de BrowserContext quente em OS thread dedicada para o site-record-pap.

Isola 100% do Playwright Sync API (`sync_playwright`, Chromium, BrowserContext,
Page) em **1 única OS thread dedicada persistente** (`pap-warm-playwright`),
mantendo a *main thread* do `run_pap_worker.py` completamente livre de event
loop `asyncio` (eliminando `django.core.exceptions.SynchronousOnlyOperation`
sem recorrer a `DJANGO_ALLOW_ASYNC_UNSAFE`).

Regras de segurança:
- Controlado por `PAP_WORKER_WARM_CONTEXT_ENABLED` (default True).
- Afinidade estrita de OS thread: criação, reuso, execução de jobs, renovação
  preventiva (45 min), reciclagem e shutdown do Playwright ocorrem exclusivamente
  na thread dedicada persistente do holder.
- Ponte explícita `executar_orm_em_thread_limpa(fn, *args, **kwargs)` para
  operações Django ORM inevitáveis durante um job na thread do Playwright,
  executando em thread limpa sem event loop `asyncio` e chamando
  `django.db.close_old_connections()` antes e depois.
- Entre jobs: persiste `storage_state` (se `has_pap_auth=True`), fecha abas/popups
  extras mantendo no máximo 1 página principal e mantém o contexto aberto.
- No início de cada job: checa mudança de matrícula, `updated_at` no Redis
  (reload se outro serviço renovou) e saúde do browser/contexto (recycle em crash).
- Reciclagem preventiva por contagem (`PAP_WORKER_MAX_JOBS_PER_BROWSER=100`) ou
  idade (`PAP_WORKER_MAX_BROWSER_AGE_MIN=360`), logando jobs atendidos e RSS.
- Shutdown seguro (`SIGTERM`/`SIGINT`): flush de `storage_state` e fechamento limpo.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import Future
import logging
import queue
import threading
import time
from typing import Any, Callable, Optional, Tuple, TypeVar

from django.conf import settings

from crm_app import pap_session_store

logger = logging.getLogger(__name__)

_DEFAULT_MAX_JOBS = 100
_DEFAULT_MAX_AGE_MIN = 360.0
_FRESHNESS_MARGIN_SECONDS = 1.0
_DEFAULT_ORM_BRIDGE_TIMEOUT_SECONDS = 60.0
_DEFAULT_SHUTDOWN_TIMEOUT_SECONDS = 30.0

_STOP_SENTINEL = object()

_T = TypeVar("_T")

_thread_local = threading.local()


def warm_context_enabled() -> bool:
    return bool(getattr(settings, "PAP_WORKER_WARM_CONTEXT_ENABLED", True))


def max_jobs_per_browser() -> int:
    try:
        val = int(
            getattr(settings, "PAP_WORKER_MAX_JOBS_PER_BROWSER", _DEFAULT_MAX_JOBS)
            or _DEFAULT_MAX_JOBS
        )
        return max(1, val)
    except (TypeError, ValueError):
        return _DEFAULT_MAX_JOBS


def max_browser_age_seconds() -> float:
    try:
        minutos = float(
            getattr(settings, "PAP_WORKER_MAX_BROWSER_AGE_MIN", _DEFAULT_MAX_AGE_MIN)
            or _DEFAULT_MAX_AGE_MIN
        )
        return max(60.0, minutos * 60.0)
    except (TypeError, ValueError):
        return _DEFAULT_MAX_AGE_MIN * 60.0


def _ler_rss_mb() -> Optional[float]:
    """Lê RSS aproximado do processo atual em MB (Linux /proc ou resource; seguro em Windows)."""
    try:
        with open("/proc/self/status", encoding="utf-8") as fh:
            for linha in fh:
                if linha.startswith("VmRSS:"):
                    partes = linha.split()
                    if len(partes) >= 2:
                        return round(int(partes[1]) / 1024.0, 1)
    except OSError:
        pass
    try:
        import resource  # type: ignore[import-not-found]

        rss_kb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return round(float(rss_kb) / 1024.0, 1)
    except Exception:
        return None


def _tem_event_loop_ativo() -> bool:
    """Retorna True se a OS thread atual possui um event loop asyncio em execução."""
    try:
        asyncio.get_running_loop()
        return True
    except RuntimeError:
        return False


def executar_orm_em_thread_limpa(
    fn: Callable[..., _T],
    *args: Any,
    timeout_seconds: float = _DEFAULT_ORM_BRIDGE_TIMEOUT_SECONDS,
    **kwargs: Any,
) -> _T:
    """Ponte síncrona para executar ORM/Django fora de um event loop asyncio.

    - Se a thread atual NÃO tiver event loop asyncio ativo (ex.: main thread do
      `run_pap_worker.py` ou testes unitários), executa `fn(*args, **kwargs)`
      diretamente sem custo extra.
    - Se a thread atual TIVER event loop asyncio ativo (ex.: thread dedicada do
      Playwright Sync), executa `fn(*args, **kwargs)` em uma thread limpa sem
      event loop, chamando `close_old_connections()` antes e depois.
    """
    if not _tem_event_loop_ativo():
        return fn(*args, **kwargs)

    resultado: list[Any] = [None]
    erro: list[Optional[BaseException]] = [None]

    def _alvo() -> None:
        import django.db

        try:
            django.db.close_old_connections()
            resultado[0] = fn(*args, **kwargs)
        except BaseException as exc:  # noqa: BLE001 - repassado à thread chamadora
            erro[0] = exc
        finally:
            try:
                django.db.close_old_connections()
            except Exception:
                pass

    t = threading.Thread(target=_alvo, name="pap-orm-bridge", daemon=True)
    t.start()
    t.join(timeout=timeout_seconds)
    if erro[0] is not None:
        raise erro[0]
    if t.is_alive():
        raise TimeoutError(
            f"executar_orm_em_thread_limpa expirou após {timeout_seconds}s"
        )
    return resultado[0]


def ativar_holder_thread_atual(holder: Optional["PapWarmSessionHolder"]) -> None:
    """Associa (ou limpa) o holder quente na thread atual do worker."""
    _thread_local.warm_holder = holder


def obter_holder_thread_atual() -> Optional["PapWarmSessionHolder"]:
    """Retorna o holder quente ativo na OS thread atual, se habilitado."""
    holder = getattr(_thread_local, "warm_holder", None)
    if holder is None:
        return None
    if not warm_context_enabled():
        return None
    if holder.owner_thread_id != threading.get_ident():
        logger.warning(
            "[PAP WARM] Uso cross-thread bloqueado (owner=%s atual=%s) — fallback cold-start.",
            holder.owner_thread_id,
            threading.get_ident(),
        )
        return None
    return holder


def _erro_indica_browser_morto(exc: Optional[BaseException]) -> bool:
    if exc is None:
        return False
    msg = f"{type(exc).__name__}: {exc}".lower()
    sinais = (
        "targetclosederror",
        "target closed",
        "page closed",
        "browser has been closed",
        "context has been closed",
        "connection closed",
        "playwright already stopped",
        "cannot switch to a different thread",
    )
    return any(s in msg for s in sinais)


class PapWarmSessionHolder:
    """Mantém um único `PAPNioAutomation` quente em 1 OS thread dedicada persistente.

    A *main thread* nunca inicializa `sync_playwright()` — todas as operações
    Playwright (criação, reuso, jobs, renovação de 45 min, reciclagem e shutdown)
    são serializadas na fila da thread dedicada `pap-warm-playwright`.
    """

    def __init__(
        self,
        *,
        automation_factory: Optional[Callable[..., Any]] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._automation_factory = automation_factory
        self._clock = clock

        self.automacao: Optional[Any] = None
        self.matricula: str = ""
        self.last_loaded_updated_at: float = 0.0
        self.jobs_atendidos: int = 0
        self.browser_criado_em: float = 0.0
        self._precisa_reciclar: bool = False

        self._cmd_queue: "queue.Queue[Any]" = queue.Queue()
        self._state_lock = threading.Lock()
        self._encerrado = False
        self._ready_event = threading.Event()
        self._worker_thread_id: int = 0
        self._worker_thread = threading.Thread(
            target=self._loop_thread_dedicada,
            name="pap-warm-playwright",
            daemon=True,
        )
        self._worker_thread.start()
        self._ready_event.wait(timeout=5.0)

    @property
    def worker_thread_id(self) -> int:
        return self._worker_thread_id

    @property
    def owner_thread_id(self) -> int:
        """ID da OS thread dedicada dona exclusiva do Playwright Sync."""
        return self._worker_thread_id

    def _loop_thread_dedicada(self) -> None:
        self._worker_thread_id = threading.get_ident()
        ativar_holder_thread_atual(self)
        self._ready_event.set()
        try:
            while True:
                item = self._cmd_queue.get()
                if item is None:
                    break
                cmd, args, kwargs, fut = item
                if cmd is _STOP_SENTINEL:
                    try:
                        self._reciclar_interno(motivo="shutdown", salvar_antes=True)
                    except BaseException as exc:  # noqa: BLE001
                        if not fut.done():
                            fut.set_exception(exc)
                    else:
                        if not fut.done():
                            fut.set_result(None)
                    break
                try:
                    res = cmd(*args, **kwargs)
                except BaseException as exc:  # noqa: BLE001
                    if not fut.done():
                        fut.set_exception(exc)
                else:
                    if not fut.done():
                        fut.set_result(res)
        finally:
            ativar_holder_thread_atual(None)

    def _garantir_mesma_thread(self) -> None:
        atual = threading.get_ident()
        if atual != self._worker_thread_id:
            raise RuntimeError(
                f"PapWarmSessionHolder só pode executar Playwright na OS thread dedicada "
                f"(owner={self._worker_thread_id}, atual={atual})."
            )

    def submeter(
        self,
        fn: Callable[..., _T],
        *args: Any,
        **kwargs: Any,
    ) -> Future:
        """Enfileira `fn(*args, **kwargs)` na thread dedicada e retorna uma `Future`."""
        with self._state_lock:
            if self._encerrado or not self._worker_thread.is_alive():
                raise RuntimeError(
                    "Thread dedicada do PapWarmSessionHolder já foi encerrada."
                )
            fut: Future = Future()
            self._cmd_queue.put((fn, args, kwargs, fut))
            return fut

    def executar_na_thread(
        self,
        fn: Callable[..., _T],
        *args: Any,
        timeout: Optional[float] = None,
        **kwargs: Any,
    ) -> _T:
        """Executa `fn(*args, **kwargs)` exclusivamente na OS thread dedicada do Playwright."""
        if threading.get_ident() == self._worker_thread_id:
            return fn(*args, **kwargs)
        fut = self.submeter(fn, *args, **kwargs)
        return fut.result(timeout=timeout)

    def _criar_automacao(self, **kwargs: Any) -> Any:
        if self._automation_factory is not None:
            return self._automation_factory(**kwargs)
        from crm_app.services_pap_nio import PAPNioAutomation

        return PAPNioAutomation(**kwargs)

    def _browser_vivo(self) -> bool:
        auto = self.automacao
        if auto is None or not getattr(auto, "sessao_iniciada", False):
            return False
        ctx = getattr(auto, "context", None)
        page = getattr(auto, "page", None)
        browser = getattr(auto, "browser", None)
        if ctx is None or page is None or browser is None:
            return False
        try:
            if hasattr(browser, "is_connected") and not browser.is_connected():
                return False
            if hasattr(page, "is_closed") and page.is_closed():
                return False
            _ = page.url
            return True
        except Exception as exc:
            logger.warning(
                "[PAP WARM] Contexto/browser indisponível (%s) — será reciclado.",
                type(exc).__name__,
            )
            return False

    def _atingiu_limite_reciclagem(self) -> Optional[str]:
        if self.automacao is None:
            return None
        max_jobs = max_jobs_per_browser()
        if self.jobs_atendidos >= max_jobs:
            return f"max_jobs ({self.jobs_atendidos}/{max_jobs})"
        max_age = max_browser_age_seconds()
        if (
            self.browser_criado_em > 0
            and (self._clock() - self.browser_criado_em) >= max_age
        ):
            idade_min = (self._clock() - self.browser_criado_em) / 60.0
            return f"max_age ({idade_min:.1f}m/{max_age / 60.0:.0f}m)"
        return None

    def _redis_mais_novo_que_holder(self, matricula: str) -> bool:
        meta = pap_session_store.obter_metadados_sessao_cache(matricula)
        if not meta:
            return False
        redis_ts = float(meta.get("updated_at") or 0.0)
        has_auth = bool(meta.get("has_pap_auth"))
        if not has_auth or redis_ts <= 0:
            return False
        return redis_ts > (self.last_loaded_updated_at + _FRESHNESS_MARGIN_SECONDS)

    def _fechar_abas_extras(self) -> None:
        auto = self.automacao
        if auto is None:
            return
        ctx = getattr(auto, "context", None)
        main_page = getattr(auto, "page", None)
        if ctx is None:
            return
        try:
            pages = list(getattr(ctx, "pages", None) or [])
        except Exception:
            return
        if not pages:
            return
        if main_page is None or main_page not in pages:
            main_page = pages[0]
            auto.page = main_page
        for p in pages:
            if p is main_page:
                continue
            try:
                if not (hasattr(p, "is_closed") and p.is_closed()):
                    p.close()
            except Exception:
                pass

    def _persistir_estado_se_autenticado(self) -> float:
        auto = self.automacao
        if auto is None:
            return self.last_loaded_updated_at
        try:
            if getattr(auto, "context", None) and auto._sessao_pap_autenticada():
                auto._persistir_storage_state()
                meta = pap_session_store.obter_metadados_sessao_cache(self.matricula)
                if meta and float(meta.get("updated_at") or 0.0) > 0:
                    self.last_loaded_updated_at = float(meta["updated_at"])
                else:
                    self.last_loaded_updated_at = time.time()
        except Exception as exc:
            logger.warning(
                "[PAP WARM] Falha ao persistir storage_state: %s",
                type(exc).__name__,
            )
        return self.last_loaded_updated_at

    def _reciclar_interno(
        self, *, motivo: str = "manual", salvar_antes: bool = True
    ) -> None:
        self._garantir_mesma_thread()
        auto = self.automacao
        if auto is None:
            self._precisa_reciclar = False
            return
        rss_mb = _ler_rss_mb()
        logger.info(
            "[PAP WARM] Reciclando browser (motivo=%s, matricula=%s, jobs=%d, rss_mb=%s).",
            motivo,
            self.matricula or "-",
            self.jobs_atendidos,
            rss_mb if rss_mb is not None else "n/a",
        )
        if salvar_antes:
            self._persistir_estado_se_autenticado()
        try:
            auto._fechar_sessao(fazer_logout=False)
        except Exception as exc:
            logger.warning(
                "[PAP WARM] Erro ao fechar sessão durante reciclagem: %s",
                type(exc).__name__,
            )
        finally:
            self.automacao = None
            self.matricula = ""
            self.jobs_atendidos = 0
            self.browser_criado_em = 0.0
            self._precisa_reciclar = False

    def reciclar(self, *, motivo: str = "manual", salvar_antes: bool = True) -> None:
        """Persiste estado válido (opcional), loga métricas/RSS e fecha o Chromium atual."""
        self.executar_na_thread(
            self._reciclar_interno,
            motivo=motivo,
            salvar_antes=salvar_antes,
        )

    def encerrar(self, *, timeout: float = _DEFAULT_SHUTDOWN_TIMEOUT_SECONDS) -> None:
        """Shutdown limpo (SIGTERM/SIGINT): salva storage_state saudável, fecha browser e encerra a thread."""
        if threading.get_ident() == self._worker_thread_id:
            self._reciclar_interno(motivo="shutdown", salvar_antes=True)
            with self._state_lock:
                self._encerrado = True
            return

        fut: Optional[Future] = None
        with self._state_lock:
            if self._encerrado:
                return
            self._encerrado = True
            if self._worker_thread.is_alive():
                fut = Future()
                self._cmd_queue.put((_STOP_SENTINEL, (), {}, fut))

        if fut is not None:
            try:
                fut.result(timeout=timeout)
            except Exception as exc:
                logger.warning(
                    "[PAP WARM] Encerramento da thread dedicada não concluiu em %.1fs (%s).",
                    timeout,
                    type(exc).__name__,
                )
        if self._worker_thread.is_alive():
            self._worker_thread.join(timeout=min(5.0, timeout))

    def _atualizar_config_por_job(
        self,
        auto: Any,
        *,
        vendedor_nome: str,
        capture_screenshots: bool,
        optimize_for_credit: bool,
        telefone_aviso_mfa: str,
        url_pos_login: Optional[str],
    ) -> None:
        auto.vendedor_nome = vendedor_nome
        auto.capture_screenshots = capture_screenshots
        auto.optimize_for_credit = optimize_for_credit
        auto.telefone_aviso_mfa = (telefone_aviso_mfa or "").strip()
        if url_pos_login is not None:
            auto.url_pos_login = url_pos_login
        if hasattr(auto, "erros") and isinstance(auto.erros, list):
            auto.erros = []
        if hasattr(auto, "captured_global_xhrs") and isinstance(
            auto.captured_global_xhrs, list
        ):
            auto.captured_global_xhrs = []

    def _obter_ou_iniciar_interno(
        self,
        *,
        matricula_pap: str,
        senha_pap: str,
        vendedor_nome: str = "",
        headless: bool = True,
        capture_screenshots: bool = False,
        optimize_for_credit: bool = False,
        telefone_aviso_mfa: str = "",
        url_pos_login: Optional[str] = None,
    ) -> Tuple[Optional[Any], bool, str]:
        self._garantir_mesma_thread()
        mat = (matricula_pap or "").strip().upper()

        if self._precisa_reciclar:
            self._reciclar_interno(motivo="erro_anterior", salvar_antes=False)

        motivo_limite = self._atingiu_limite_reciclagem()
        if motivo_limite:
            self._reciclar_interno(motivo=motivo_limite, salvar_antes=True)

        if self.automacao is not None and self.matricula and self.matricula != mat:
            self._reciclar_interno(
                motivo=f"troca_matricula:{self.matricula}->{mat}",
                salvar_antes=True,
            )

        if self.automacao is not None and self._redis_mais_novo_que_holder(mat):
            self._reciclar_interno(
                motivo="redis_updated_at_mais_novo", salvar_antes=False
            )

        if self.automacao is not None and not self._browser_vivo():
            self._reciclar_interno(motivo="browser_morto", salvar_antes=False)

        # Caminho quente: BrowserContext já vivo e autenticado
        if self.automacao is not None and getattr(self.automacao, "logado", False):
            self._atualizar_config_por_job(
                self.automacao,
                vendedor_nome=vendedor_nome,
                capture_screenshots=capture_screenshots,
                optimize_for_credit=optimize_for_credit,
                telefone_aviso_mfa=telefone_aviso_mfa,
                url_pos_login=url_pos_login,
            )
            self._fechar_abas_extras()
            try:
                ok_ativo, msg_ativo = self.automacao.garantir_sessao_ativa(
                    url_pos_login
                )
                if ok_ativo:
                    logger.info(
                        "[PAP WARM] Reusando BrowserContext quente (matricula=%s, jobs=%d).",
                        mat,
                        self.jobs_atendidos,
                    )
                    return self.automacao, True, msg_ativo or "Sessão quente ativa."
                logger.warning(
                    "[PAP WARM] Sessão quente não validou (%s) — reciclando contexto.",
                    (msg_ativo or "")[:120],
                )
            except Exception as exc:
                logger.warning(
                    "[PAP WARM] Erro ao validar sessão quente (%s) — reciclando.",
                    type(exc).__name__,
                )
            self._reciclar_interno(motivo="falha_validacao_quente", salvar_antes=False)

        # Caminho inicial ou pós-reciclagem: abre 1 browser e mantém quente
        _caminho, _origem, ts_carregado = (
            pap_session_store.preparar_sessao_com_metadados(mat)
        )
        auto = self._criar_automacao(
            matricula_pap=matricula_pap,
            senha_pap=senha_pap,
            vendedor_nome=vendedor_nome,
            headless=headless,
            capture_screenshots=capture_screenshots,
            optimize_for_credit=optimize_for_credit,
            telefone_aviso_mfa=telefone_aviso_mfa,
            url_pos_login=url_pos_login,
        )
        sucesso, msg = auto.iniciar_sessao()
        if not sucesso:
            try:
                auto._fechar_sessao(fazer_logout=False)
            except Exception:
                pass
            return None, False, msg or "Falha ao iniciar sessão PAP."

        self.automacao = auto
        self.matricula = mat
        self.browser_criado_em = self._clock()
        self.jobs_atendidos = 0
        self._precisa_reciclar = False
        meta_pos = pap_session_store.obter_metadados_sessao_cache(mat)
        meta_ts = float(meta_pos.get("updated_at") or 0.0) if meta_pos else 0.0
        self.last_loaded_updated_at = max(ts_carregado, meta_ts) or time.time()
        logger.info(
            "[PAP WARM] BrowserContext quente inicializado (matricula=%s, rss_mb=%s).",
            mat,
            _ler_rss_mb() or "n/a",
        )
        return auto, True, msg or "Sessão iniciada com sucesso!"

    def obter_ou_iniciar(
        self,
        *,
        matricula_pap: str,
        senha_pap: str,
        vendedor_nome: str = "",
        headless: bool = True,
        capture_screenshots: bool = False,
        optimize_for_credit: bool = False,
        telefone_aviso_mfa: str = "",
        url_pos_login: Optional[str] = None,
    ) -> Tuple[Optional[Any], bool, str]:
        """Retorna `(automacao, sucesso, msg)` reusando o BrowserContext na thread dedicada."""
        return self.executar_na_thread(
            self._obter_ou_iniciar_interno,
            matricula_pap=matricula_pap,
            senha_pap=senha_pap,
            vendedor_nome=vendedor_nome,
            headless=headless,
            capture_screenshots=capture_screenshots,
            optimize_for_credit=optimize_for_credit,
            telefone_aviso_mfa=telefone_aviso_mfa,
            url_pos_login=url_pos_login,
        )

    def _finalizar_job_interno(
        self,
        *,
        sucesso: bool = True,
        exc: Optional[BaseException] = None,
    ) -> None:
        self._garantir_mesma_thread()
        if self.automacao is None:
            return
        if _erro_indica_browser_morto(exc) or not self._browser_vivo():
            self._precisa_reciclar = True
            self._reciclar_interno(motivo="crash_durante_job", salvar_antes=False)
            return

        self._fechar_abas_extras()
        self._persistir_estado_se_autenticado()
        self.jobs_atendidos += 1

        motivo_limite = self._atingiu_limite_reciclagem()
        if motivo_limite:
            self._reciclar_interno(motivo=motivo_limite, salvar_antes=True)

    def finalizar_job(
        self,
        *,
        sucesso: bool = True,
        exc: Optional[BaseException] = None,
    ) -> None:
        """Executado após cada job na thread dedicada: persiste storage_state e limpa abas."""
        self.executar_na_thread(
            self._finalizar_job_interno,
            sucesso=sucesso,
            exc=exc,
        )

    def _renovar_sessao_interno(
        self, bo: Any, *, telefone_aviso: str = ""
    ) -> Tuple[bool, str]:
        self._garantir_mesma_thread()
        from crm_app.services_pap_nio import PAP_CONSULTA_OS_URL

        matricula = (getattr(bo, "matricula", "") or "").strip()
        senha = (getattr(bo, "senha", "") or "").strip()
        if not matricula or not senha:
            return False, "credencial incompleta"

        auto, ok, msg = self._obter_ou_iniciar_interno(
            matricula_pap=matricula,
            senha_pap=senha,
            vendedor_nome=f"Renew-{matricula}",
            headless=getattr(settings, "PAP_HEADLESS", True),
            capture_screenshots=False,
            optimize_for_credit=False,
            telefone_aviso_mfa=telefone_aviso,
            url_pos_login=PAP_CONSULTA_OS_URL,
        )
        if not ok or auto is None:
            return False, msg or "falha na renovação"

        self._fechar_abas_extras()
        self._persistir_estado_se_autenticado()
        return True, msg or "ok"

    def renovar_sessao(self, bo: Any, *, telefone_aviso: str = "") -> Tuple[bool, str]:
        """Keep-alive preventivo na mesma OS thread dedicada (sem 2º Chromium e sem ORM)."""
        return self.executar_na_thread(
            self._renovar_sessao_interno,
            bo,
            telefone_aviso=telefone_aviso,
        )


def adquirir_automacao_pap(
    *,
    matricula_pap: str,
    senha_pap: str,
    vendedor_nome: str = "",
    headless: bool = True,
    capture_screenshots: bool = False,
    optimize_for_credit: bool = False,
    telefone_aviso_mfa: str = "",
    url_pos_login: Optional[str] = None,
) -> Tuple[Optional[Any], bool, bool, str]:
    """Ponto único para handlers do worker: usa holder quente se ativo ou cai em cold-start.

    Retorna `(automacao, gerenciada_pelo_holder, sucesso_sessao, msg_sessao)`.
    """
    holder = obter_holder_thread_atual()
    if holder is not None:
        try:
            auto, ok, msg = holder.obter_ou_iniciar(
                matricula_pap=matricula_pap,
                senha_pap=senha_pap,
                vendedor_nome=vendedor_nome,
                headless=headless,
                capture_screenshots=capture_screenshots,
                optimize_for_credit=optimize_for_credit,
                telefone_aviso_mfa=telefone_aviso_mfa,
                url_pos_login=url_pos_login,
            )
            return auto, True, ok, msg
        except Exception as exc:
            logger.warning(
                "[PAP WARM] Falha inesperada no holder quente (%s) — fallback para cold-start.",
                type(exc).__name__,
            )
            try:
                holder.reciclar(motivo="fallback_cold_start", salvar_antes=False)
            except Exception:
                pass

    # Fallback cold-start (também usado quando PAP_WORKER_WARM_CONTEXT_ENABLED=False ou fora do worker)
    from crm_app.services_pap_nio import PAPNioAutomation

    kwargs: dict[str, Any] = {
        "matricula_pap": matricula_pap,
        "senha_pap": senha_pap,
        "vendedor_nome": vendedor_nome,
        "headless": headless,
        "capture_screenshots": capture_screenshots,
        "optimize_for_credit": optimize_for_credit,
        "telefone_aviso_mfa": telefone_aviso_mfa,
    }
    if url_pos_login is not None:
        kwargs["url_pos_login"] = url_pos_login
    auto = PAPNioAutomation(**kwargs)
    ok, msg = auto.iniciar_sessao()
    if not ok:
        try:
            auto._fechar_sessao()
        except Exception:
            pass
    return auto, False, ok, msg


def liberar_automacao_pap(
    automacao: Optional[Any],
    *,
    gerenciada_pelo_holder: bool,
    sucesso: bool = True,
    exc: Optional[BaseException] = None,
) -> None:
    """Finaliza uso da automação: mantém viva no holder quente ou fecha no cold-start."""
    if gerenciada_pelo_holder:
        holder = obter_holder_thread_atual()
        if holder is not None:
            holder.finalizar_job(sucesso=sucesso, exc=exc)
            return
    if automacao is not None:
        try:
            automacao._fechar_sessao()
        except Exception:
            pass
