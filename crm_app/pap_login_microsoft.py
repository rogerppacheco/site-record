"""Classificação da tela de login Microsoft do PAP, sem enviar credencial."""

from __future__ import annotations

import re

DOMINIO_EMAIL_PAP = "vtalcorp.onmicrosoft.com"
ESPERA_APROVACAO_MFA_SEGUNDOS = 180

# Cookies que a Microsoft grava quando a pessoa fica conectada e o dispositivo é lembrado.
# esctx, buid e fpc são de uma tentativa no meio do caminho e não autenticam de novo.
NOMES_COOKIE_DISPOSITIVO_MICROSOFT = frozenset({
    "estsauthpersistent",
    "estsauthlight",
    "aadsso",
})

_ERROS_CREDENCIAL = (
    "password is incorrect",
    "account or password is incorrect",
    "senha está incorreta",
    "senha esta incorreta",
    "conta ou senha",
    "couldn't find an account",
    "couldn’t find an account",
    "não encontramos uma conta",
    "nao encontramos uma conta",
    "username may be incorrect",
    "nome de usuário pode estar incorreto",
    "nome de usuario pode estar incorreto",
    "account has been locked",
    "conta foi bloqueada",
    "conta bloqueada",
    "muitas tentativas",
    "too many attempts",
    "aadsts50126",
    "aadsts50053",
)

_KMSI = (
    "stay signed in",
    "permanecer conectado",
    "manter conectado",
    "continuar conectado",
)

_CADASTRO = (
    "more information required",
    "mais informações necessárias",
    "mais informacoes necessarias",
    "keep your account secure",
    "mantenha sua conta segura",
    # Pós-Authenticator: "Vamos manter sua conta segura… Agora não"
    # (não confundir com MFA genérico "verificar sua identidade").
    "vamos manter sua conta segura",
    "manter sua conta segura",
    "outra forma de verificar",
    "configurar outra forma",
    "ajudaremos você a configurar",
    "ajudaremos voce a configurar",
    "set up another way",
    "help you set up",
    "scan the qr code",
    "escaneie o código qr",
    "escaneie o codigo qr",
)

_TIPO_CONTA = (
    "que tipo de conta deseja usar",
    "which type of account do you want to use",
    "conta corporativa ou de estudante",
    "work or school account",
)

_ESCOLHER_CONTA = (
    "pick an account",
    "escolha uma conta",
    "escolher uma conta",
)

# "Escolha uma forma de entrar" — lista Authenticator / senha antes do push.
_ESCOLHER_METODO = (
    "escolha uma forma de entrar",
    "choose a way to sign in",
    "choose how to verify",
    "escolha como verificar",
    "verify your identity in another way",
    "verificar sua identidade de outra forma",
)

_FIDO = (
    "detecção facial",
    "deteccao facial",
    "impressão digital",
    "impressao digital",
    "chave de segurança",
    "chave de seguranca",
    "security key",
    "windows hello",
    "passkey",
    "face, fingerprint",
    "face fingerprint",
    "rosto ou impressão",
    "rosto ou impressao",
    "pin ou chave",
    "hello for business",
    "biometric",
    "biometria",
)

_MFA = (
    "authenticator",
    "approve a request",
    "approve sign in",
    "aprovar uma solicitação",
    "aprovar uma solicitacao",
    "enter the number",
    "digite o número",
    "digite o numero",
    "enter the code",
    "insira o código",
    "insira o codigo",
    "verify your identity",
    "verificar sua identidade",
    "we'll call",
    "we’ll call",
    "vamos ligar",
    "atenda a chamada",
    "solicitação de entrada",
    "solicitacao de entrada",
    "código de verificação",
    "codigo de verificacao",
    "verification code",
    "não perguntar novamente",
    "nao perguntar novamente",
    "don't ask again",
    "dont ask again",
)


def email_acesso_microsoft(matricula: str) -> str:
    """TT123456 vira TT123456@vtalcorp.onmicrosoft.com. Não duplica o domínio."""
    bruto = (matricula or "").strip()
    if not bruto:
        return ""
    if "@" in bruto:
        return bruto
    return f"{bruto}@{DOMINIO_EMAIL_PAP}"


def storage_so_dispositivo_microsoft(dados: dict) -> dict | None:
    """
    Deixa no arquivo de sessão só o que faz a Microsoft tratar o navegador como o mesmo dispositivo.

    O cookie da sessão do PAP sai. O cookie persistente da Microsoft fica, para a próxima
    consulta não pedir o Authenticator de novo enquanto a Nio aceitar o dispositivo.
    """
    if not isinstance(dados, dict):
        return None
    cookies = []
    for cookie in dados.get("cookies") or []:
        if not isinstance(cookie, dict):
            continue
        nome = str(cookie.get("name") or "").lower()
        dominio = str(cookie.get("domain") or "").lower()
        if "microsoft" not in dominio:
            continue
        if nome in NOMES_COOKIE_DISPOSITIVO_MICROSOFT:
            cookies.append(cookie)
    if not cookies:
        return None
    origens = []
    for origem in dados.get("origins") or []:
        if not isinstance(origem, dict):
            continue
        url = str(origem.get("origin") or "").lower()
        if "login.microsoftonline.com" in url or "login.microsoft.com" in url:
            origens.append(origem)
    return {"cookies": cookies, "origins": origens}


def extrair_numero_mfa(texto: str) -> str:
    """Número de 2–3 dígitos que o Authenticator pede para confirmar no celular."""
    bruto = texto or ""
    for linha in bruto.splitlines():
        item = linha.strip()
        if re.fullmatch(r"\d{2,3}", item):
            return item
    # Título e número na mesma linha, sem confundir com "14 dias".
    for m in re.finditer(
        r"(?:aprov\w*|approve|authenticator|digite o n[uú]mero|enter the number)"
        r".{0,60}?(?<!\d)(\d{2,3})(?!\d)"
        r"|(?<!\d)(\d{2,3})(?!\d).{0,40}?(?:aprov\w*|approve|authenticator)",
        bruto,
        flags=re.I | re.S,
    ):
        numero = next((g for g in m.groups() if g), "")
        if numero and numero not in {"14", "30", "60", "90"}:
            return numero
    return ""


def _texto_pede_senha(visivel: str) -> bool:
    """A primeira tela da Microsoft traz o campo de senha no HTML, sem pedir senha."""
    return any(
        sinal in visivel
        for sinal in (
            "enter password",
            "enter the password",
            "insira a senha",
            "digite a senha",
            "senha",
            "password",
        )
    )


def classificar_tela_microsoft(
    *,
    url: str,
    texto: str,
    email_visivel: bool,
    senha_visivel: bool,
) -> str:
    """
    Estado da tela visível.

    O campo de senha já vem no HTML da etapa do e-mail e o Playwright pode
    marcá-lo como visível. Sem o texto pedindo a senha, a etapa continua sendo o e-mail.
    """
    url_l = (url or "").lower()
    visivel = (texto or "").lower()
    no_pap = "pap.niointernet.com.br" in url_l and "login.microsoft" not in url_l
    if no_pap and not ("/login" in url_l and "administrativo" not in url_l):
        return "pap_ok"
    if any(erro in visivel for erro in _ERROS_CREDENCIAL):
        return "erro_credencial"
    if any(sinal in visivel for sinal in _KMSI):
        return "kmsi"
    if any(sinal in visivel for sinal in _CADASTRO):
        return "cadastro"
    if any(sinal in visivel for sinal in _TIPO_CONTA):
        return "tipo_conta"
    if any(sinal in visivel for sinal in _ESCOLHER_CONTA):
        return "escolher_conta"
    if any(sinal in visivel for sinal in _ESCOLHER_METODO):
        return "escolher_metodo"
    if "/bridge/fido" in url_l or any(sinal in visivel for sinal in _FIDO):
        return "fido"
    if any(sinal in visivel for sinal in _MFA):
        return "mfa"
    if email_visivel and not _texto_pede_senha(visivel):
        return "email"
    if senha_visivel:
        return "senha"
    if email_visivel:
        return "email"
    if "login.microsoftonline.com" in url_l or "login.microsoft.com" in url_l:
        return "aguardando"
    return "outro"
