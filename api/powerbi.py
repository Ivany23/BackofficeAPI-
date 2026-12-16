"""
API Power BI - Heineken (Vercel, Python). Le as tabelas do esquema `powerbi` no Neon (carregadas pelo
enviar_neon.py a partir da pasta Heineken/Fonte do SharePoint) e entrega-as em CSV, por paginas.

  GET /api/estado                                   -> JSON publico: tabelas, linhas, paginas, meses, datas
  GET /api/dados?tabela=<t>&pagina=<n>&chave=<k>    -> CSV (cabecalho + ate POR_PAGINA linhas), UTF-8
      (a chave tambem pode ir no cabecalho HTTP  x-api-key)

Variaveis de ambiente (Vercel -> Settings -> Environment Variables):
  NEON_POWERBI_URL   ligacao PostgreSQL ao Neon
  POWERBI_API_KEY    chave de leitura (quem a tiver le os dados)
"""
import csv
import hmac
import io
import json
import math
import os
from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qs, urlparse

import psycopg2

from api.auth import chave_auditor, criar_token, hash_password, verificar_token, verify_password

TABELAS = ('demographics', 'survey_visit_db', 'survey_feedback', 'product_availability_price',
           'visibility_quality')
POR_PAGINA = 10000   # PAP: ~3,2 MB por pagina (limite de resposta do Vercel: 4,5 MB)


def ligar():
    return psycopg2.connect(os.environ['NEON_POWERBI_URL'], connect_timeout=10)


def q(nome):
    return '"' + nome.replace('"', '""') + '"'


def estado():
    with ligar() as con, con.cursor() as k:
        k.execute('SELECT tabela, linhas, colunas, meses, dados_ate, carregado_em FROM powerbi.cargas')
        linhas = {r[0]: r for r in k.fetchall()}
    tabs = []
    for t in TABELAS:
        if t not in linhas:
            tabs.append({'tabela': t, 'carregada': False, 'linhas': 0, 'paginas': 0})
            continue
        _, n, cols, meses, ate, quando = linhas[t]
        tabs.append({'tabela': t, 'carregada': True, 'linhas': n, 'paginas': max(1, math.ceil(n / POR_PAGINA)),
                     'colunas': cols, 'meses': meses, 'dados_ate': ate,
                     'carregado_em': quando.isoformat(timespec='seconds')})
    return {'por_pagina': POR_PAGINA, 'tabelas': tabs}


def pagina_csv(tabela, pagina):
    with ligar() as con, con.cursor() as k:
        k.execute('SELECT colunas, linhas FROM powerbi.cargas WHERE tabela = %s', (tabela,))
        r = k.fetchone()
        if not r:
            return None, 'Tabela ainda nao carregada'
        cols, n = r
        paginas = max(1, math.ceil(n / POR_PAGINA))
        if pagina > paginas:
            return None, f'Pagina {pagina} nao existe (a tabela {tabela} tem {paginas} paginas)'
        k.execute(f'SELECT {", ".join(q(c) for c in cols)} FROM powerbi.{q(tabela)} '
                  'WHERE _linha > %s AND _linha <= %s ORDER BY _linha',
                  ((pagina - 1) * POR_PAGINA, pagina * POR_PAGINA))
        buf = io.StringIO()
        w = csv.writer(buf, lineterminator='\r\n')
        w.writerow(cols)
        w.writerows(k.fetchall())
    return buf.getvalue(), None


def painel():
    """Dados do painel (mes mais recente): totais, auditores (+ subida desde a carga anterior), dias, provincias e
    lojas para o mapa. Lido do Neon em cada pedido -> sobe sozinho a cada carga."""
    with ligar() as con, con.cursor() as k:
        k.execute('SELECT max(survey_number) FROM powerbi.survey_visit_db')
        mes = k.fetchone()[0]
        k.execute("""SELECT d.store_nu, d.sem_id, d.store_name, d.auditor_name, d.province, d.store_latitude,
                            d.store_longitude, v.status, v.survey_date
                     FROM powerbi.demographics d JOIN powerbi.survey_visit_db v ON v.visit_nu = d.visit_nu
                     WHERE d.survey_number = %s""", (mes,))
        linhas = k.fetchall()
        k.execute('SELECT count(DISTINCT visit_nu) FROM powerbi.product_availability_price WHERE survey_number = %s',
                  (mes,))
        pap = k.fetchone()[0]
        k.execute('SELECT count(*) FROM powerbi.survey_feedback WHERE survey_number = %s', (mes,))
        fb = k.fetchone()[0]
        k.execute('SELECT count(DISTINCT visit_nu) FROM powerbi.visibility_quality WHERE survey_number = %s', (mes,))
        vq = k.fetchone()[0]
        k.execute('SELECT max(carregado_em) FROM powerbi.cargas')
        carga = k.fetchone()[0]
        anterior, quando_ant = {}, None
        k.execute("SELECT to_regclass('powerbi.historico_auditores')")
        if k.fetchone()[0]:
            k.execute("""SELECT DISTINCT carregado_em FROM powerbi.historico_auditores WHERE mes = %s
                         ORDER BY carregado_em DESC LIMIT 2""", (mes,))
            cargas = [r[0] for r in k.fetchall()]
            if len(cargas) == 2:
                quando_ant = cargas[1]
                k.execute('SELECT auditor, lojas FROM powerbi.historico_auditores WHERE mes = %s AND carregado_em = %s',
                          (mes, quando_ant))
                anterior = dict(k.fetchall())
    aud, dias, prov, pontos, sem_gps = {}, {}, {}, [], 0
    for sn, sem, nome, a, pv, lat, lon, st, dia in linhas:
        done = st == 'Audit done'
        x = aud.setdefault(a or '(sem auditor)', {'lojas': 0, 'done': 0, 'not_done': 0})
        x['lojas'] += 1
        x['done' if done else 'not_done'] += 1
        y = dias.setdefault(dia, [0, 0])
        y[0 if done else 1] += 1
        prov[pv or '(sem provincia)'] = prov.get(pv or '(sem provincia)', 0) + 1
        try:
            la, lo = float(lat), float(lon)
            assert -27 <= la <= -10 and 30 <= lo <= 41.5
        except (ValueError, TypeError, AssertionError):
            sem_gps += 1
            continue
        pontos.append([round(la, 6), round(lo, 6), nome, sn, sem, a, 1 if done else 0, dia, pv or '(sem provincia)'])
    auditores = sorted(({'nome': n, **v, 'subida': (v['lojas'] - anterior[n]) if n in anterior
                         else (v['lojas'] if anterior else None)} for n, v in aud.items()),
                       key=lambda z: -z['lojas'])
    return {
        'mes': mes, 'dados_ate': max(dias) if dias else None,
        'ultima_carga': carga.isoformat(timespec='seconds') if carga else None,
        'carga_anterior': quando_ant.isoformat(timespec='seconds') if quando_ant else None,
        'kpis': {'lojas': len(linhas), 'done': sum(v['done'] for v in aud.values()),
                 'not_done': sum(v['not_done'] for v in aud.values()), 'pap_visitas': pap, 'feedbacks': fb,
                 'vq_visitas': vq, 'auditores': len(aud)},
        'auditores': auditores,
        'dias': [{'dia': d, 'done': v[0], 'not_done': v[1]} for d, v in sorted(dias.items())],
        'provincias': [{'nome': n, 'lojas': v} for n, v in sorted(prov.items(), key=lambda z: -z[1])],
        'lojas': pontos, 'sem_gps': sem_gps,
    }


def _ler_json(req):
    tam = int(req.headers.get('Content-Length', '0') or 0)
    if tam <= 0 or tam > 1_000_000:
        return {}
    bruto = req.rfile.read(tam)
    return json.loads(bruto.decode('utf-8'))


def _bearer_token(req):
    auth = req.headers.get('Authorization', '')
    if auth.lower().startswith('bearer '):
        return auth[7:].strip()
    return ''


COR_PADRAO = '#f26a1b'   # laranja Campo360 (projetos sem cor propria)
COR_PROJETOS = {'heineken': '#178a4c'}
_COR_OK = False


def _garantir_cor(cur):
    """Cria a coluna powerbi.projetos.cor se ainda nao existir (uma vez por processo)."""
    global _COR_OK
    if _COR_OK:
        return
    cur.execute("""SELECT 1 FROM information_schema.columns
                   WHERE table_schema = 'powerbi' AND table_name = 'projetos' AND column_name = 'cor'""")
    if not cur.fetchone():
        cur.execute(f"ALTER TABLE powerbi.projetos ADD COLUMN IF NOT EXISTS cor VARCHAR(7) NOT NULL DEFAULT '{COR_PADRAO}'")
        for codigo, cor in COR_PROJETOS.items():
            cur.execute('UPDATE powerbi.projetos SET cor = %s WHERE codigo = %s', (cor, codigo))
        cur.connection.commit()
    _COR_OK = True


def _cor_valida(v):
    v = (v or '').strip().lower()
    return v if len(v) == 7 and v[0] == '#' and all(c in '0123456789abcdef' for c in v[1:]) else COR_PADRAO


def _projetos_utilizador(cur, uid, perfil):
    _garantir_cor(cur)
    if perfil == 'admin':
        cur.execute('SELECT id, codigo, nome, cor FROM powerbi.projetos WHERE ativo = TRUE ORDER BY id')
    elif perfil == 'supervisor':
        cur.execute("""
            SELECT p.id, p.codigo, p.nome, p.cor
            FROM powerbi.projetos p
            JOIN powerbi.supervisor_projetos sp ON sp.projeto_id = p.id
            WHERE sp.utilizador_id = %s AND p.ativo = TRUE
            ORDER BY p.id
        """, (uid,))
    else:
        cur.execute("""
            SELECT p.id, p.codigo, p.nome, p.cor
            FROM powerbi.projetos p
            JOIN powerbi.auditor_projetos ap ON ap.projeto_id = p.id
            WHERE ap.utilizador_id = %s AND p.ativo = TRUE
            ORDER BY p.id
        """, (uid,))
    return [{'id': r[0], 'codigo': r[1], 'nome': r[2], 'cor': r[3]} for r in cur.fetchall()]


def fazer_login(username, password):
    uname = (username or '').strip().lower()
    if not uname or not password:
        return None, 'Informe o username e a palavra-passe.'
    with ligar() as con, con.cursor() as cur:
        cur.execute("""
            SELECT id, username, nome_completo, auditor_nome, perfil, password_hash, ativo
            FROM powerbi.utilizadores
            WHERE LOWER(username) = %s
        """, (uname,))
        row = cur.fetchone()
        if not row or not verify_password(password, row[5]):
            return None, 'Username ou palavra-passe inválidos.'
        uid, u_db, nome, aud_nome, perfil, _, ativo = row
        if not ativo:
            return None, 'Conta desactivada. Contacte o administrador.'
        projetos = _projetos_utilizador(cur, uid, perfil)
    api_key = os.environ.get('POWERBI_API_KEY', '')
    if not api_key:
        raise RuntimeError('POWERBI_API_KEY nao configurada no servidor')
    user = {
        'id': uid,
        'username': u_db,
        'nome_completo': nome,
        'auditor_nome': aud_nome,
        'perfil': perfil,
        'projetos': projetos,
    }
    token = criar_token({'id': uid, 'username': u_db, 'perfil': perfil, 'auditor_nome': aud_nome, 'nome_completo': nome})
    chave_dados = api_key if perfil in ('admin', 'supervisor') else chave_auditor(api_key, u_db)
    return {'token': token, 'user': user, 'chave_dados': chave_dados}, None


def admin_listar():
    with ligar() as con, con.cursor() as cur:
        _garantir_cor(cur)
        cur.execute('SELECT id, codigo, nome, ativo, cor FROM powerbi.projetos ORDER BY id')
        projetos = [{'id': r[0], 'codigo': r[1], 'nome': r[2], 'ativo': r[3], 'cor': r[4]} for r in cur.fetchall()]
        cur.execute("""
            SELECT u.id, u.username, u.nome_completo, u.auditor_nome, u.perfil, u.ativo
            FROM powerbi.utilizadores u
            ORDER BY CASE u.perfil WHEN 'admin' THEN 1 WHEN 'supervisor' THEN 2 ELSE 3 END, u.username
        """)
        users = []
        for uid, uname, nome, aud_nome, perfil, ativo in cur.fetchall():
            users.append({
                'id': uid, 'username': uname, 'nome_completo': nome,
                'auditor_nome': aud_nome or '', 'perfil': perfil, 'ativo': ativo,
                'projetos': [],
            })
        by_id = {u['id']: u for u in users}
        cur.execute('SELECT utilizador_id, projeto_id FROM powerbi.supervisor_projetos')
        for uid, pid in cur.fetchall():
            if uid in by_id and by_id[uid]['perfil'] == 'supervisor':
                by_id[uid]['projetos'].append(pid)
        cur.execute('SELECT utilizador_id, projeto_id FROM powerbi.auditor_projetos')
        for uid, pid in cur.fetchall():
            if uid in by_id and by_id[uid]['perfil'] == 'auditor':
                by_id[uid]['projetos'].append(pid)
    return {'projetos': projetos, 'utilizadores': users}


def admin_guardar_projeto(dados):
    codigo = (dados.get('codigo') or '').strip().lower()
    nome = (dados.get('nome') or '').strip()
    ativo = bool(dados.get('ativo', True))
    cor = _cor_valida(dados.get('cor'))
    if not codigo or not nome:
        return None, 'Código e nome do projeto são obrigatórios.'
    with ligar() as con, con.cursor() as cur:
        _garantir_cor(cur)
        cur.execute("""
            INSERT INTO powerbi.projetos (codigo, nome, ativo, cor)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (codigo) DO UPDATE SET nome = EXCLUDED.nome, ativo = EXCLUDED.ativo, cor = EXCLUDED.cor
            RETURNING id, codigo, nome, ativo, cor
        """, (codigo, nome, ativo, cor))
        r = cur.fetchone()
        con.commit()
    return {'id': r[0], 'codigo': r[1], 'nome': r[2], 'ativo': r[3], 'cor': r[4]}, None


def admin_guardar_utilizador(dados):
    uname = (dados.get('username') or '').strip().lower()
    nome = (dados.get('nome_completo') or '').strip()
    aud_nome = (dados.get('auditor_nome') or '').strip() or None
    perfil = (dados.get('perfil') or '').strip().lower()
    password = dados.get('password') or ''
    ativo = bool(dados.get('ativo', True))
    proj_ids = [int(x) for x in (dados.get('projetos') or [])]
    if not uname or not nome or perfil not in ('admin', 'supervisor', 'auditor'):
        return None, 'Username, nome completo e perfil válido são obrigatórios.'
    with ligar() as con, con.cursor() as cur:
        cur.execute('SELECT id FROM powerbi.utilizadores WHERE LOWER(username) = %s', (uname,))
        existe = cur.fetchone()
        if existe:
            uid = existe[0]
            if password:
                cur.execute("""
                    UPDATE powerbi.utilizadores
                    SET nome_completo = %s, auditor_nome = %s, perfil = %s, ativo = %s, password_hash = %s
                    WHERE id = %s
                """, (nome, aud_nome, perfil, ativo, hash_password(password), uid))
            else:
                cur.execute("""
                    UPDATE powerbi.utilizadores
                    SET nome_completo = %s, auditor_nome = %s, perfil = %s, ativo = %s
                    WHERE id = %s
                """, (nome, aud_nome, perfil, ativo, uid))
        else:
            if not password:
                return None, 'Palavra-passe obrigatória para novo utilizador.'
            cur.execute("""
                INSERT INTO powerbi.utilizadores (username, nome_completo, auditor_nome, perfil, password_hash, ativo)
                VALUES (%s, %s, %s, %s, %s, %s)
                RETURNING id
            """, (uname, nome, aud_nome, perfil, hash_password(password), ativo))
            uid = cur.fetchone()[0]

        cur.execute('DELETE FROM powerbi.supervisor_projetos WHERE utilizador_id = %s', (uid,))
        cur.execute('DELETE FROM powerbi.auditor_projetos WHERE utilizador_id = %s', (uid,))
        if perfil == 'supervisor':
            for pid in proj_ids:
                cur.execute('INSERT INTO powerbi.supervisor_projetos (utilizador_id, projeto_id) VALUES (%s, %s) ON CONFLICT DO NOTHING', (uid, pid))
        elif perfil == 'auditor':
            for pid in proj_ids:
                cur.execute('INSERT INTO powerbi.auditor_projetos (utilizador_id, projeto_id) VALUES (%s, %s) ON CONFLICT DO NOTHING', (uid, pid))
        con.commit()
    return {'ok': True, 'id': uid, 'username': uname}, None


class handler(BaseHTTPRequestHandler):
    def _responder(self, codigo, corpo, tipo, extra=None):
        dados = corpo.encode('utf-8')
        self.send_response(codigo)
        self.send_header('Content-Type', tipo)
        self.send_header('Content-Length', str(len(dados)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Access-Control-Allow-Headers', 'x-api-key, authorization, content-type')
        self.send_header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS')
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(dados)

    def _erro(self, codigo, msg):
        self._responder(codigo, json.dumps({'erro': msg}, ensure_ascii=False), 'application/json; charset=utf-8')

    def do_OPTIONS(self):
        self._responder(204, '', 'text/plain')

    def do_HEAD(self):
        self.do_GET()

    def do_POST(self):
        try:
            url = urlparse(self.path)
            rota = url.path.rstrip('/')
            dados = _ler_json(self)
            if rota.endswith('/login'):
                res, erro = fazer_login(dados.get('username'), dados.get('password'))
                if erro:
                    return self._erro(401, erro)
                return self._responder(200, json.dumps(res, ensure_ascii=False), 'application/json; charset=utf-8')

            sessao = verificar_token(_bearer_token(self))
            if not sessao:
                return self._erro(401, 'Sessão expirada ou inválida.')

            if rota.endswith('/alterar_password'):
                atual = dados.get('password_atual') or ''
                nova = dados.get('password_nova') or ''
                if len(nova) < 6:
                    return self._erro(400, 'A nova palavra-passe deve ter pelo menos 6 caracteres.')
                with ligar() as con, con.cursor() as cur:
                    cur.execute('SELECT password_hash FROM powerbi.utilizadores WHERE id = %s', (sessao['id'],))
                    r = cur.fetchone()
                    if not r or not verify_password(atual, r[0]):
                        return self._erro(403, 'Palavra-passe actual incorrecta.')
                    cur.execute('UPDATE powerbi.utilizadores SET password_hash = %s WHERE id = %s',
                                (hash_password(nova), sessao['id']))
                    con.commit()
                return self._responder(200, json.dumps({'ok': True}), 'application/json; charset=utf-8')

            if sessao.get('perfil') != 'admin':
                return self._erro(403, 'Acesso reservado ao administrador.')

            if rota.endswith('/admin/projeto'):
                res, erro = admin_guardar_projeto(dados)
                if erro:
                    return self._erro(400, erro)
                return self._responder(200, json.dumps(res, ensure_ascii=False), 'application/json; charset=utf-8')

            if rota.endswith('/admin/utilizador'):
                res, erro = admin_guardar_utilizador(dados)
                if erro:
                    return self._erro(400, erro)
                return self._responder(200, json.dumps(res, ensure_ascii=False), 'application/json; charset=utf-8')

            return self._erro(404, 'Rota não encontrada')
        except Exception as e:  # noqa: BLE001
            self._erro(500, f'{type(e).__name__}: {e}')

    def do_GET(self):
        try:
            url = urlparse(self.path)
            rota = url.path.rstrip('/')
            p = {k: v[0] for k, v in parse_qs(url.query).items()}
            if rota.endswith('/sessao'):
                sessao = verificar_token(_bearer_token(self))
                if not sessao:
                    return self._erro(401, 'Sessão expirada ou inválida.')
                return self._responder(200, json.dumps({'ok': True, 'sessao': sessao}, ensure_ascii=False),
                                       'application/json; charset=utf-8')
            if rota.endswith('/admin/dados'):
                sessao = verificar_token(_bearer_token(self))
                if not sessao or sessao.get('perfil') != 'admin':
                    return self._erro(403, 'Acesso reservado ao administrador.')
                return self._responder(200, json.dumps(admin_listar(), ensure_ascii=False),
                                       'application/json; charset=utf-8')
            if p.get('acao') == 'estado' or rota.endswith('/estado'):
                return self._responder(200, json.dumps(estado(), ensure_ascii=False),
                                       'application/json; charset=utf-8')
            esperada = os.environ.get('POWERBI_API_KEY', '')
            dada = p.get('chave') or self.headers.get('x-api-key') or ''
            if not esperada:
                return self._erro(500, 'POWERBI_API_KEY nao configurada no servidor')
            if not hmac.compare_digest(dada.encode(), esperada.encode()):
                return self._erro(403, 'Chave invalida')
            if p.get('acao') == 'painel' or url.path.rstrip('/').endswith('/painel'):
                return self._responder(200, json.dumps(painel(), ensure_ascii=False, separators=(',', ':')),
                                       'application/json; charset=utf-8')
            tabela = p.get('tabela', '')
            if tabela not in TABELAS:
                return self._erro(400, f'tabela tem de ser uma de: {", ".join(TABELAS)}')
            try:
                pagina = int(p.get('pagina', '1'))
                assert pagina >= 1
            except (ValueError, AssertionError):
                return self._erro(400, 'pagina tem de ser um numero inteiro >= 1')
            corpo, erro = pagina_csv(tabela, pagina)
            if erro:
                return self._erro(404, erro)
            self._responder(200, corpo, 'text/csv; charset=utf-8',
                            {'Content-Disposition': f'inline; filename="{tabela}_p{pagina}.csv"'})
        except Exception as e:  # noqa: BLE001
            self._erro(500, f'{type(e).__name__}: {e}')
