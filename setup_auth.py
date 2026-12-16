"""
Cria as tabelas de autenticacao e projetos no Neon (esquema powerbi) e regista:
  - Projeto inicial: heineken (Heineken Retail Audit)
  - Administrador: jorge.matavel
  - Auditores existentes em demographics / product_availability_price (username = nome.sobrenome)

Uso: python setup_auth.py
"""
import os
import secrets
from pathlib import Path

import psycopg2

from api.auth import gerar_username, hash_password
from api.powerbi import _garantir_cor

AQUI = Path(__file__).resolve().parent


def gerar_senha_forte(tam=14):
    mai = 'ABCDEFGHJKLMNPQRSTUVWXYZ'
    min_ = 'abcdefghijkmnopqrstuvwxyz'
    dig = '23456789'
    sim = '!@#$%&*?'
    todos = mai + min_ + dig + sim
    chars = [secrets.choice(mai), secrets.choice(mai), secrets.choice(min_), secrets.choice(min_),
             secrets.choice(dig), secrets.choice(dig), secrets.choice(sim), secrets.choice(sim)] + \
            [secrets.choice(todos) for _ in range(max(4, tam - 8))]
    secrets.SystemRandom().shuffle(chars)
    return ''.join(chars)

DDL = """
CREATE TABLE IF NOT EXISTS powerbi.projetos (
    id SERIAL PRIMARY KEY,
    codigo VARCHAR(50) UNIQUE NOT NULL,
    nome VARCHAR(120) NOT NULL,
    ativo BOOLEAN NOT NULL DEFAULT TRUE,
    cor VARCHAR(7) NOT NULL DEFAULT '#f26a1b',
    criado_em TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS powerbi.utilizadores (
    id SERIAL PRIMARY KEY,
    username VARCHAR(100) UNIQUE NOT NULL,
    nome_completo VARCHAR(200) NOT NULL,
    auditor_nome VARCHAR(200),
    perfil VARCHAR(20) NOT NULL CHECK (perfil IN ('admin', 'supervisor', 'auditor')),
    password_hash TEXT NOT NULL,
    ativo BOOLEAN NOT NULL DEFAULT TRUE,
    criado_em TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS powerbi.supervisor_projetos (
    utilizador_id INTEGER NOT NULL REFERENCES powerbi.utilizadores(id) ON DELETE CASCADE,
    projeto_id INTEGER NOT NULL REFERENCES powerbi.projetos(id) ON DELETE CASCADE,
    PRIMARY KEY (utilizador_id, projeto_id)
);

CREATE TABLE IF NOT EXISTS powerbi.auditor_projetos (
    utilizador_id INTEGER NOT NULL REFERENCES powerbi.utilizadores(id) ON DELETE CASCADE,
    projeto_id INTEGER NOT NULL REFERENCES powerbi.projetos(id) ON DELETE CASCADE,
    PRIMARY KEY (utilizador_id, projeto_id)
);
"""


def carregar_env():
    env = AQUI / '.env'
    if env.exists():
        for linha in env.read_text(encoding='utf-8').splitlines():
            if '=' in linha and not linha.startswith('#'):
                k, v = linha.split('=', 1)
                os.environ.setdefault(k.strip(), v.strip())


def main():
    carregar_env()
    with psycopg2.connect(os.environ['NEON_POWERBI_URL'], connect_timeout=15) as con, con.cursor() as cur:
        cur.execute(DDL)
        _garantir_cor(cur)  # bases antigas: acrescenta a coluna cor (Heineken verde, restantes laranja)

        # 1. Projeto Heineken
        cur.execute("""
            INSERT INTO powerbi.projetos (codigo, nome, ativo, cor)
            VALUES ('heineken', 'Heineken Retail Audit', TRUE, '#178a4c')
            ON CONFLICT (codigo) DO UPDATE SET nome = EXCLUDED.nome
            RETURNING id
        """)
        heineken_id = cur.fetchone()[0]

        # 2. Administrador jorge.matavel
        senha_adm = gerar_senha_forte(16)
        cur.execute("""
            INSERT INTO powerbi.utilizadores (username, nome_completo, perfil, password_hash, ativo)
            VALUES ('jorge.matavel', 'Jorge Matavel', 'admin', %s, TRUE)
            ON CONFLICT (username) DO NOTHING
            RETURNING id
        """, (hash_password(senha_adm),))
        if cur.fetchone():
            print(f'  [NOVO admin] jorge.matavel -> {senha_adm}')

        # 3. Auditores existentes nas tabelas
        cur.execute("""
            SELECT DISTINCT auditor_name FROM (
                SELECT auditor_name FROM powerbi.demographics WHERE auditor_name IS NOT NULL AND auditor_name <> ''
                UNION
                SELECT auditor_name FROM powerbi.product_availability_price WHERE auditor_name IS NOT NULL AND auditor_name <> ''
            ) t ORDER BY 1
        """)
        auditores = [r[0] for r in cur.fetchall()]
        criados = 0
        for nome in auditores:
            uname = gerar_username(nome)
            if not uname:
                continue
            senha_aud = gerar_senha_forte(14)
            cur.execute("""
                INSERT INTO powerbi.utilizadores (username, nome_completo, auditor_nome, perfil, password_hash, ativo)
                VALUES (%s, %s, %s, 'auditor', %s, TRUE)
                ON CONFLICT (username) DO UPDATE SET auditor_nome = EXCLUDED.auditor_nome
                RETURNING id, (xmax = 0) AS inserido
            """, (uname, nome, nome, hash_password(senha_aud)))
            uid, inserido = cur.fetchone()
            if inserido:
                print(f'  [NOVO auditor] {uname} -> {senha_aud}')
            cur.execute("""
                INSERT INTO powerbi.auditor_projetos (utilizador_id, projeto_id)
                VALUES (%s, %s)
                ON CONFLICT DO NOTHING
            """, (uid, heineken_id))
            criados += 1

        con.commit()
    print(f'[OK] Schema criado. Projeto heineken (id={heineken_id}), admin jorge.matavel, {criados} auditores sincronizados.')


if __name__ == '__main__':
    main()
