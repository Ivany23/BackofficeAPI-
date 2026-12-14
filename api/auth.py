"""
Autenticacao e autorizacao (Admin, Supervisor de Projetos, Auditor).
Sem dependencias externas: usa hashlib (PBKDF2-SHA256) e hmac da biblioteca padrao.
"""
import base64
import hashlib
import hmac
import json
import os
import time
import unicodedata

TOKEN_TTL_SEGUNDOS = 7 * 24 * 3600  # 7 dias (evita consultas repetidas ao Neon)
PBKDF2_ITERS = 100_000


def normalizar_texto(texto: str) -> str:
    nfkd = unicodedata.normalize('NFKD', texto or '')
    return ''.join(c for c in nfkd if not unicodedata.combining(c)).strip()


def gerar_username(nome_completo: str) -> str:
    """Converte 'Armenia Josefa Cuamba' -> 'armenia.cuamba'."""
    limpo = normalizar_texto(nome_completo).lower()
    partes = [p for p in limpo.split() if p]
    if not partes:
        return ''
    if len(partes) == 1:
        return partes[0]
    return f'{partes[0]}.{partes[-1]}'


def hash_password(password: str) -> str:
    sal = os.urandom(16)
    dk = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), sal, PBKDF2_ITERS)
    return f'pbkdf2_sha256${PBKDF2_ITERS}${base64.b64encode(sal).decode()}${base64.b64encode(dk).decode()}'


def verify_password(password: str, stored: str) -> bool:
    try:
        alg, iters_s, sal_b64, hash_b64 = stored.split('$', 3)
        if alg != 'pbkdf2_sha256':
            return False
        sal = base64.b64decode(sal_b64)
        esperado = base64.b64decode(hash_b64)
        atual = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), sal, int(iters_s))
        return hmac.compare_digest(atual, esperado)
    except Exception:
        return False


def _segredo() -> bytes:
    chave = os.environ.get('AUTH_SECRET') or os.environ.get('POWERBI_API_KEY') or ''
    if not chave:
        raise RuntimeError('POWERBI_API_KEY nao configurada')
    return chave.encode('utf-8')


def criar_token(dados: dict, ttl: int = TOKEN_TTL_SEGUNDOS) -> str:
    corpo = dict(dados)
    corpo['exp'] = int(time.time()) + ttl
    raw = json.dumps(corpo, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    b64 = base64.urlsafe_b64encode(raw).decode('ascii').rstrip('=')
    sig = hmac.new(_segredo(), b64.encode('ascii'), hashlib.sha256).digest()
    sig_b64 = base64.urlsafe_b64encode(sig).decode('ascii').rstrip('=')
    return f'{b64}.{sig_b64}'


def verificar_token(token: str) -> dict | None:
    try:
        b64, sig_b64 = token.split('.', 1)
        esperada = hmac.new(_segredo(), b64.encode('ascii'), hashlib.sha256).digest()
        atual = base64.urlsafe_b64decode(sig_b64 + '===')
        if not hmac.compare_digest(atual, esperada):
            return None
        raw = base64.urlsafe_b64decode(b64 + '===')
        dados = json.loads(raw.decode('utf-8'))
        if dados.get('exp', 0) < int(time.time()):
            return None
        return dados
    except Exception:
        return None


def chave_auditor(api_key: str, username: str) -> str:
    """Deriva a chave de decifragem do ficheiro estatico do auditor (sem tocar no Neon)."""
    mac = hmac.new(api_key.encode('utf-8'), f'auditor:{username.lower()}'.encode('utf-8'), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(mac).decode('ascii')
