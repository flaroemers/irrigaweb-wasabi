"""IrrigaWeb Wasabi — API REST (JSON e XML) do controle térmico simulado do PI.

Rotas sob /api/v1. Ver README.md da pasta implementacao para exemplos.
"""
import json
import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from functools import wraps
from hashlib import sha256
from hmac import compare_digest

import requests
from flask import Flask, request, send_from_directory
from sqlalchemy import URL, create_engine, text
from sqlalchemy.exc import IntegrityError, OperationalError

from formatos import ErroAPI, ler_corpo, responder

DATABASE_URL = os.environ.get("DATABASE_URL") or URL.create(
    "mysql+pymysql", username="wasabi", password=os.environ["DB_PASSWORD"],
    host="db", port=3306, database="wasabi", query={"charset": "utf8mb4"},
)
TOKEN_OPERADOR = os.environ.get("TOKEN_OPERADOR", "")
TOKEN_SIMULADOR = os.environ.get("TOKEN_SIMULADOR", "")
FATOR_TEMPO = int(os.environ.get("FATOR_TEMPO", "1"))

VALIDADE_COMANDO_S = 30          # comando pendente expira depois disso
LIMITE_ATRASO_S = 60             # telemetria mais velha que isso = comunicação atrasada
CACHE_PREVISAO_MIN = 30
IDADE_MAX_METEOROLOGIA_MIN = 45
PREVISAO_RESERVA_MAX_H = 24        # /previsao mostra a última salva (marcada) se a Open-Meteo falhar
TAMANHO_LOTE = 5
TS_TELEMETRIA_S = 10
REF_MIN = int(os.environ.get("REF_MIN_C", "10"))   # faixa da referência térmica (°C, inteira)
REF_MAX = int(os.environ.get("REF_MAX_C", "25"))
TIPO_REFERENCIA = "definir_referencia_termica"
TIPO_FATOR = "definir_fator_tempo"
TIPO_DISTURBIO = "aplicar_disturbio"
FATORES_TEMPO = (1, 60)          # 1 = tempo real ("normal"), 60 = acelerado
DIST_MAX_C = 10.0                # amplitude do pulso de distúrbio aceita: -10 a +10 °C
DURACAO_PULSO_S = 3600           # o distúrbio é um pulso de 1 h de tempo simulado
# Ponto de operação do modelo do PI: temperatura ambiente de projeto (Tin = T_amb + y).
# O distúrbio é o desvio da temperatura ambiente em relação a ela: T_amb = T_BASE + disturbio_c.
T_BASE = float(os.environ.get("T_BASE_C", "22.0"))
# tipo do comando -> (campo em "parametros", coluna de controladores atualizada quando aplicado)
TIPOS_COMANDO = {
    TIPO_REFERENCIA: ("referencia_c", "referencia_aplicada_c"),
    TIPO_FATOR: ("fator", "fator_tempo"),
    TIPO_DISTURBIO: ("disturbio_c", "disturbio_c"),
}
ESTADOS_COMANDO = {"pendente", "aplicado", "rejeitado", "expirado"}
SENTIDOS = {"resfriar", "aquecer", "parado"}

URUPEMA = {"latitude": -27.95278, "longitude": -49.87306}
OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"
OPEN_METEO_PARAMS = {
    **URUPEMA,
    "hourly": "temperature_2m,relative_humidity_2m,precipitation",
    "current": "temperature_2m",
    "forecast_hours": 24,
    "timezone": "America/Sao_Paulo",
}
FONTE_PREVISAO = "Open-Meteo (open-meteo.com), dados sob licença CC BY 4.0"

app = Flask(__name__, static_folder="static", static_url_path="/static")
app.config.update(MAX_CONTENT_LENGTH=16 * 1024, TOKEN_OPERADOR=TOKEN_OPERADOR,
                  TOKEN_SIMULADOR=TOKEN_SIMULADOR)
app.json.sort_keys = False
app.json.ensure_ascii = False
engine = create_engine(DATABASE_URL, pool_pre_ping=True, pool_recycle=1800)

# Colunas acrescentadas depois da primeira versão do banco: (tabela, coluna, definição)
_MIGRACOES = [
    ("controladores", "fator_tempo", f"SMALLINT NOT NULL DEFAULT {FATOR_TEMPO}"),
    ("controladores", "disturbio_c", "DECIMAL(3,1) NOT NULL DEFAULT 0"),
    ("controladores", "pulso_comando_id", "BIGINT NULL"),
    ("telemetrias", "fator_tempo", "SMALLINT NULL"),
    ("telemetrias", "disturbio_c", "DECIMAL(3,1) NOT NULL DEFAULT 0"),
    ("telemetrias", "temperatura_urupema_c", "DECIMAL(4,1) NULL"),
    ("telemetrias", "temperatura_ambiente_c", "DECIMAL(4,1) NULL"),
    ("telemetrias", "disturbio_restante_s", "INT NULL"),
    ("telemetrias", "ruido_ambiente_c", "DECIMAL(4,3) NULL"),
    ("telemetrias", "meteorologia_em", "DATETIME NULL"),
    ("telemetrias", "meteorologia_estado", "VARCHAR(8) NULL"),
    ("telemetrias", "pulso_comando_id", "BIGINT NULL"),
]

_SQL_LOTES = """CREATE TABLE IF NOT EXISTS lotes_telemetria (
    id BIGINT AUTO_INCREMENT PRIMARY KEY,
    controlador_id INT NOT NULL,
    sessao_id VARCHAR(40) NOT NULL,
    primeira_sequencia INT NOT NULL,
    recebido_em DATETIME NOT NULL,
    conteudo_sha256 CHAR(64) NOT NULL,
    FOREIGN KEY (controlador_id) REFERENCES controladores(id),
    UNIQUE KEY uq_lote (controlador_id, sessao_id, primeira_sequencia),
    KEY ix_lote_recente (controlador_id, id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"""


def migrar_banco():
    """Acrescenta colunas novas num banco criado por uma versão anterior do init.sql."""
    if engine.dialect.name != "mysql":
        return
    with engine.connect() as conn:
        if conn.execute(text("SELECT GET_LOCK(CONCAT('irrigaweb-schema:', DATABASE()), 30)")).scalar_one() != 1:
            raise RuntimeError("não foi possível obter o lock da migração")
        try:
            for tabela, coluna, definicao in _MIGRACOES:
                existe = conn.execute(
                    text("SELECT COUNT(*) FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE() "
                         "AND TABLE_NAME = :t AND COLUMN_NAME = :c"), {"t": tabela, "c": coluna}
                ).scalar_one()
                if not existe:
                    conn.execute(text(f"ALTER TABLE {tabela} ADD COLUMN {coluna} {definicao}"))
            conn.execute(text(_SQL_LOTES))
            # nome do perfil do controlador (o mesmo PERFIL_ID do simulador)
            conn.execute(text("UPDATE controladores SET perfil_id = 'Controlador EE PI' "
                              "WHERE perfil_id = 'pi_matlab_ts10_v6'"))
            conn.commit()
        finally:
            # Libera no mesmo socket. Em erro ou queda, descarte a conexão para não devolver um lock ao pool.
            try:
                conn.execute(text("SELECT RELEASE_LOCK(CONCAT('irrigaweb-schema:', DATABASE()))"))
            except OperationalError:
                conn.invalidate()


migrar_banco()


# ---------------------------------------------------------------- utilidades
def agora():
    """UTC sem fuso (é como o MySQL guarda DATETIME)."""
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ") if dt else None


def ler_iso(valor, campo):
    try:
        dt = datetime.fromisoformat(str(valor).replace("Z", "+00:00"))
    except ValueError:
        raise ErroAPI(400, f"{campo} deve estar em ISO 8601, ex.: 2026-11-20T13:00:00Z")
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt.replace(microsecond=0)


def num(v):
    return float(v) if isinstance(v, Decimal) else v


def inteiro(v):
    return isinstance(v, int) and not isinstance(v, bool)


def paginacao():
    try:
        limite = int(request.args.get("limite", 50))
        offset = int(request.args.get("offset", 0))
    except ValueError:
        raise ErroAPI(400, "limite e offset devem ser inteiros")
    if not 1 <= limite <= 200 or offset < 0:
        raise ErroAPI(400, "limite deve estar entre 1 e 200 e offset não pode ser negativo")
    return limite, offset


def exige_token(chave):
    """Escrita sempre autenticada, inclusive sem segredo provisionado."""

    def decorador(func):
        @wraps(func)
        def envolto(*args, **kwargs):
            esperado = app.config[chave]
            cabecalho = request.headers.get("Authorization", "")
            if (not esperado or not cabecalho.startswith("Bearer ")
                    or not compare_digest(cabecalho[7:].encode(), esperado.encode())):
                raise ErroAPI(401, "token ausente ou inválido")
            return func(*args, **kwargs)

        return envolto

    return decorador


def buscar_controlador(conn, cid, *, bloquear=False):
    sql = "SELECT * FROM controladores WHERE id = :id" + (" FOR UPDATE" if bloquear else "")
    linha = conn.execute(text(sql), {"id": cid}).mappings().first()
    if not linha:
        raise ErroAPI(404, f"controlador {cid} não encontrado")
    return linha


def expirar_pendentes(conn):
    """Marca como expirados os comandos pendentes vencidos e registra o evento."""
    momento = agora()
    vencidos = conn.execute(
        text("SELECT id FROM comandos WHERE estado = 'pendente' AND expira_em < :t FOR UPDATE"),
        {"t": momento},
    ).scalars().all()
    for cmd_id in vencidos:
        conn.execute(text("UPDATE comandos SET estado = 'expirado' WHERE id = :id"), {"id": cmd_id})
        conn.execute(
            text("INSERT INTO eventos_comando (comando_id, estado, detalhe, ocorrido_em) "
                 "VALUES (:id, 'expirado', 'sem resposta do simulador dentro da validade', :t)"),
            {"id": cmd_id, "t": momento},
        )


def comando_dict(linha, eventos=None):
    dados = {
        "id": linha["id"],
        "controlador_id": linha["controlador_id"],
        "tipo": linha["tipo"],
        "parametros": json.loads(linha["parametros_json"]),
        "estado": linha["estado"],
        "solicitado_em": iso(linha["solicitado_em"]),
        "expira_em": iso(linha["expira_em"]),
    }
    if eventos is not None:
        dados["eventos"] = [
            {"id": e["id"], "estado": e["estado"], "detalhe": e["detalhe"], "ocorrido_em": iso(e["ocorrido_em"])}
            for e in eventos
        ]
    return dados


def telemetria_dict(linha):
    return {
        "id": linha["id"],
        "sessao_id": linha["sessao_id"],
        "sequencia": linha["sequencia"],
        "medido_em": iso(linha["medido_em"]),
        "recebido_em": iso(linha["recebido_em"]),
        "tempo_simulado_s": linha["tempo_simulado_s"],
        "tin_c": num(linha["tin_c"]),
        "referencia_c": num(linha["referencia_c"]),
        "u_v": num(linha["u_v"]),
        "pwm_0_255": linha["pwm_0_255"],
        "sentido": linha["sentido"],
        "fator_tempo": linha["fator_tempo"],
        "disturbio_c": num(linha["disturbio_c"]),
        "temperatura_urupema_c": num(linha["temperatura_urupema_c"]),
        "ruido_ambiente_c": num(linha["ruido_ambiente_c"]),
        "meteorologia_em": iso(linha["meteorologia_em"]),
        "meteorologia_estado": linha["meteorologia_estado"],
        "pulso_comando_id": linha["pulso_comando_id"],
        "disturbio_restante_s": linha["disturbio_restante_s"],
        "temperatura_ambiente_c": num(linha["temperatura_ambiente_c"]) if linha["temperatura_ambiente_c"] is not None
        else round(T_BASE + num(linha["disturbio_c"]), 1),
    }


# ----------------------------------------------------------------- erros
@app.errorhandler(ErroAPI)
def tratar_erro_api(e):
    return responder({"erro": e.mensagem}, e.status, raiz="erro")


@app.errorhandler(413)
def corpo_grande(_e):
    return responder({"erro": "corpo excede 16 KiB"}, 413, raiz="erro")


@app.errorhandler(OperationalError)
def tratar_banco_fora(_e):
    return responder({"erro": "banco de dados indisponível"}, 503, raiz="erro")


@app.errorhandler(404)
def tratar_404(_e):
    return responder({"erro": "rota não encontrada"}, 404, raiz="erro")


@app.errorhandler(405)
def tratar_405(_e):
    return responder({"erro": "método não permitido nesta rota"}, 405, raiz="erro")


# ----------------------------------------------------------------- páginas
@app.get("/")
def pagina_inicial():
    return send_from_directory(app.static_folder, "index.html")


@app.get("/api/v1/health")
def health():
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
    except OperationalError:
        return responder({"status": "erro", "banco": "indisponível"}, 503)
    return responder({"status": "ok", "banco": "ok", "horario": iso(agora())})


# ------------------------------------------------- item 3: consulta por chave
def ultima_medicao(conn, cid):
    return conn.execute(text("SELECT * FROM telemetrias WHERE controlador_id = :id "
                             "ORDER BY medido_em DESC, id DESC LIMIT 1"),
                        {"id": cid}).mappings().first()


def pulso_atual(conn, ctrl, ultima):
    """Um quadro só informa o andamento do pulso associado ao comando que o gerou."""
    versao = ctrl["pulso_comando_id"]
    amplitude = num(ctrl["disturbio_c"])
    if not amplitude:
        return 0.0, 0
    if versao is None:
        if ultima and ultima["disturbio_c"] == ctrl["disturbio_c"]:
            return amplitude, ultima["disturbio_restante_s"] or 0
        return 0.0, 0
    if not ultima or ultima["pulso_comando_id"] != versao:
        ultima = conn.execute(text("SELECT disturbio_c, disturbio_restante_s FROM telemetrias "
                                   "WHERE controlador_id = :id AND pulso_comando_id = :versao "
                                   "ORDER BY medido_em DESC, id DESC LIMIT 1"),
                              {"id": ctrl["id"], "versao": versao}).mappings().first()
    if not ultima:
        return amplitude, DURACAO_PULSO_S
    restante = ultima["disturbio_restante_s"] or 0
    return (num(ultima["disturbio_c"]), restante) if restante else (0.0, 0)


@app.get("/api/v1/controladores/<int:cid>")
def consultar_controlador(cid):
    with engine.connect() as conn:
        ctrl = buscar_controlador(conn, cid)
        ultima = ultima_medicao(conn, cid)
        dist, restante = pulso_atual(conn, ctrl, ultima)

    dados = {
        "id": ctrl["id"],
        "nome": ctrl["nome"],
        "origem": "simulado",
        "perfil_id": ctrl["perfil_id"],
        "habilitado": bool(ctrl["habilitado"]),
        "referencia_aplicada_c": num(ctrl["referencia_aplicada_c"]),
        "referencia_min_c": REF_MIN,
        "referencia_max_c": REF_MAX,
        "tin_c": None, "u_v": None, "pwm_0_255": None, "sentido": None,
        "tempo_simulado_s": None, "ultima_atualizacao": None, "ultimo_recebimento": None, "idade_s": None,
        "comunicacao": "sem_dados",
        "fator_tempo": ctrl["fator_tempo"],
        "fatores_tempo": list(FATORES_TEMPO),
        "disturbio_c": dist,
        "pulso_comando_id": ctrl["pulso_comando_id"],
        "disturbio_max_c": DIST_MAX_C,
        "disturbio_duracao_s": DURACAO_PULSO_S,
        "disturbio_restante_s": restante,
        "temperatura_base_c": T_BASE,
        "temperatura_urupema_c": None,
        "temperatura_ambiente_c": None,
    }
    if ultima:
        idade = max(0, int((agora() - ultima["medido_em"]).total_seconds()))
        dados.update({
            "tin_c": num(ultima["tin_c"]),
            "u_v": num(ultima["u_v"]),
            "pwm_0_255": ultima["pwm_0_255"],
            "sentido": ultima["sentido"],
            "tempo_simulado_s": ultima["tempo_simulado_s"],
            "ultima_atualizacao": iso(ultima["medido_em"]),
            "ultimo_recebimento": iso(ultima["recebido_em"]),
            "idade_s": idade,
            "comunicacao": "ok" if idade <= LIMITE_ATRASO_S else "atrasada",
            "temperatura_urupema_c": num(ultima["temperatura_urupema_c"]),
            "temperatura_ambiente_c": num(ultima["temperatura_ambiente_c"]),
        })
    return responder(dados, raiz="controlador")


@app.get("/api/v1/comandos/<int:cmd_id>")
def consultar_comando(cmd_id):
    with engine.begin() as conn:
        expirar_pendentes(conn)
        cmd = conn.execute(text("SELECT * FROM comandos WHERE id = :id"), {"id": cmd_id}).mappings().first()
        if not cmd:
            raise ErroAPI(404, f"comando {cmd_id} não encontrado")
        eventos = conn.execute(
            text("SELECT * FROM eventos_comando WHERE comando_id = :id ORDER BY id"), {"id": cmd_id}
        ).mappings().all()
    return responder(comando_dict(cmd, eventos), raiz="comando")


# --------------------------------------- item 2: envio de comando e status
@app.post("/api/v1/controladores/<int:cid>/comandos")
@exige_token("TOKEN_OPERADOR")
def criar_comando(cid):
    corpo = ler_corpo()
    tipo = corpo.get("tipo")
    if not isinstance(tipo, str) or tipo not in TIPOS_COMANDO:
        raise ErroAPI(400, "tipo deve ser um de: " + ", ".join(TIPOS_COMANDO))
    parametros = corpo.get("parametros")
    campo = TIPOS_COMANDO[tipo][0]
    valor = parametros.get(campo) if isinstance(parametros, dict) else None
    if tipo == TIPO_REFERENCIA and (not inteiro(valor) or not REF_MIN <= valor <= REF_MAX):
        raise ErroAPI(400, f"referencia_c deve ser inteira entre {REF_MIN} e {REF_MAX}")
    if tipo == TIPO_FATOR and (not inteiro(valor) or valor not in FATORES_TEMPO):
        raise ErroAPI(400, "fator deve ser " + " ou ".join(map(str, FATORES_TEMPO)) + " (1 = tempo real)")
    if tipo == TIPO_DISTURBIO:
        if not isinstance(valor, (int, float)) or isinstance(valor, bool) or not -DIST_MAX_C <= valor <= DIST_MAX_C:
            raise ErroAPI(400, f"disturbio_c deve ser numérico entre {-DIST_MAX_C:g} e {DIST_MAX_C:g}")
        valor = round(float(valor), 1)

    momento = agora()
    with engine.begin() as conn:
        buscar_controlador(conn, cid)
        resultado = conn.execute(
            text("INSERT INTO comandos (controlador_id, tipo, parametros_json, estado, solicitado_em, expira_em) "
                 "VALUES (:c, :tipo, :p, 'pendente', :s, :e)"),
            {"c": cid, "tipo": tipo, "p": json.dumps({campo: valor}),
             "s": momento, "e": momento + timedelta(seconds=VALIDADE_COMANDO_S)},
        )
        cmd = conn.execute(text("SELECT * FROM comandos WHERE id = :id"),
                           {"id": resultado.lastrowid}).mappings().first()
    return responder(comando_dict(cmd, []), 201, raiz="comando",
                     headers={"Location": f"/api/v1/comandos/{cmd['id']}"})


@app.post("/api/v1/comandos/<int:cmd_id>/eventos")
@exige_token("TOKEN_SIMULADOR")
def registrar_evento(cmd_id):
    corpo = ler_corpo()
    estado = corpo.get("estado")
    if estado not in ("aplicado", "rejeitado"):
        raise ErroAPI(400, "estado deve ser 'aplicado' ou 'rejeitado'")
    detalhe = corpo.get("detalhe")
    detalhe = str(detalhe)[:255] if detalhe is not None else None

    with engine.begin() as conn:
        expirar_pendentes(conn)
        cmd = conn.execute(text("SELECT * FROM comandos WHERE id = :id FOR UPDATE"),
                           {"id": cmd_id}).mappings().first()
        if not cmd:
            raise ErroAPI(404, f"comando {cmd_id} não encontrado")
        if cmd["estado"] != "pendente":
            raise ErroAPI(409, f"comando {cmd_id} já está '{cmd['estado']}'")
        momento = agora()
        conn.execute(text("UPDATE comandos SET estado = :e WHERE id = :id"), {"e": estado, "id": cmd_id})
        conn.execute(
            text("INSERT INTO eventos_comando (comando_id, estado, detalhe, ocorrido_em) "
                 "VALUES (:id, :e, :d, :t)"),
            {"id": cmd_id, "e": estado, "d": detalhe, "t": momento},
        )
        if estado == "aplicado" and cmd["tipo"] in TIPOS_COMANDO:
            campo, coluna = TIPOS_COMANDO[cmd["tipo"]]      # coluna vem da tabela fixa acima
            valor = json.loads(cmd["parametros_json"])[campo]
            if cmd["tipo"] == TIPO_DISTURBIO:
                conn.execute(text("UPDATE controladores SET disturbio_c = :v, pulso_comando_id = :versao "
                                  "WHERE id = :c"), {"v": valor, "c": cmd["controlador_id"], "versao": cmd_id})
            else:
                conn.execute(text(f"UPDATE controladores SET {coluna} = :v WHERE id = :c"),
                             {"v": valor, "c": cmd["controlador_id"]})
        cmd = conn.execute(text("SELECT * FROM comandos WHERE id = :id"), {"id": cmd_id}).mappings().first()
        eventos = conn.execute(text("SELECT * FROM eventos_comando WHERE comando_id = :id ORDER BY id"),
                               {"id": cmd_id}).mappings().all()
    return responder(comando_dict(cmd, eventos), 201, raiz="comando")


def ler_quadro(cid, q, recebido):
    if not isinstance(q, dict):
        raise ErroAPI(400, "cada quadro deve ser um objeto")
    obrigatorios = ["sessao_id", "sequencia", "medido_em", "tempo_simulado_s",
                    "tin_c", "referencia_c", "u_v", "pwm_0_255", "sentido"]
    faltando = [c for c in obrigatorios if q.get(c) is None]
    if faltando:
        raise ErroAPI(400, "campos obrigatórios ausentes: " + ", ".join(faltando))
    faixas = {"tin_c": (-999.99, 999.99), "referencia_c": (REF_MIN, REF_MAX), "u_v": (-12, 12)}
    for campo, (lo, hi) in faixas.items():
        v = q[campo]
        if not isinstance(v, (int, float)) or isinstance(v, bool) or not lo <= v <= hi:
            raise ErroAPI(400, f"{campo} deve estar entre {lo} e {hi}")
    if not all(inteiro(q[c]) for c in ("sequencia", "tempo_simulado_s", "pwm_0_255")):
        raise ErroAPI(400, "sequencia, tempo_simulado_s e pwm_0_255 devem ser inteiros")
    if not isinstance(q["sentido"], str) or q["sentido"] not in SENTIDOS or not 0 <= q["pwm_0_255"] <= 255:
        raise ErroAPI(400, "sentido ou pwm_0_255 fora do permitido")
    if not isinstance(q["sessao_id"], str) or not 1 <= len(q["sessao_id"]) <= 40:
        raise ErroAPI(400, "sessao_id deve ter de 1 a 40 caracteres")
    if not 1 <= q["sequencia"] <= 2147483647 or not 0 <= q["tempo_simulado_s"] <= 2147483647:
        raise ErroAPI(400, "sequencia ou tempo_simulado_s fora da faixa")
    valores = {
        "c": cid, "s": q["sessao_id"], "seq": q["sequencia"],
        "m": ler_iso(q["medido_em"], "medido_em"), "r": recebido, "ts": q["tempo_simulado_s"],
        "tin": q["tin_c"], "ref": q["referencia_c"], "u": q["u_v"], "pwm": q["pwm_0_255"], "sent": q["sentido"],
        "fator": q.get("fator_tempo") if inteiro(q.get("fator_tempo")) else None,
        "dist": q.get("disturbio_c", 0),
        "turu": q.get("temperatura_urupema_c"),
        "tamb": q.get("temperatura_ambiente_c"),
        "rest": q.get("disturbio_restante_s"),
        "ruido": q.get("ruido_ambiente_c"),
        "met_em": ler_iso(q["meteorologia_em"], "meteorologia_em") if q.get("meteorologia_em") is not None else None,
        "met_estado": q.get("meteorologia_estado"),
        "pulso": q.get("pulso_comando_id"),
    }
    if valores["rest"] is not None and (not inteiro(valores["rest"]) or not 0 <= valores["rest"] <= DURACAO_PULSO_S):
        raise ErroAPI(400, f"disturbio_restante_s deve ser inteiro entre 0 e {DURACAO_PULSO_S}")
    for chave, lo, hi in (("turu", -50, 60), ("tamb", -61, 71), ("ruido", -1, 1)):
        v = valores[chave]
        if v is not None and (not isinstance(v, (int, float)) or isinstance(v, bool) or not lo <= v <= hi):
            raise ErroAPI(400, "temperatura ou ruído ambiente fora da faixa")
    if not isinstance(valores["dist"], (int, float)) or isinstance(valores["dist"], bool) \
            or not abs(valores["dist"]) <= DIST_MAX_C:
        raise ErroAPI(400, f"disturbio_c deve ser numérico entre {-DIST_MAX_C:g} e {DIST_MAX_C:g}")
    if valores["met_estado"] is not None and valores["met_estado"] not in ("atual", "retida", "base"):
        raise ErroAPI(400, "meteorologia_estado inválido")
    pulso = valores["pulso"]
    if pulso is not None and (not inteiro(pulso) or not 0 < pulso < 2**63):
        raise ErroAPI(400, "pulso_comando_id inválido")
    return valores


def gravar_quadro(conn, valores):
    try:
        with conn.begin_nested():
            resultado = conn.execute(
                text("INSERT INTO telemetrias (controlador_id, sessao_id, sequencia, medido_em, recebido_em, "
                     "tempo_simulado_s, tin_c, referencia_c, u_v, pwm_0_255, sentido, fator_tempo, disturbio_c, "
                     "temperatura_urupema_c, temperatura_ambiente_c, disturbio_restante_s, ruido_ambiente_c, "
                     "meteorologia_em, meteorologia_estado, pulso_comando_id) "
                     "VALUES (:c, :s, :seq, :m, :r, :ts, :tin, :ref, :u, :pwm, :sent, :fator, :dist, "
                     ":turu, :tamb, :rest, :ruido, :met_em, :met_estado, :pulso)"), valores,
            )
        return resultado.lastrowid, True
    except IntegrityError as e:
        if e.orig.args[:1] != (1062,):
            raise
        tel_id = conn.execute(
            text("SELECT id FROM telemetrias WHERE controlador_id = :c AND sessao_id = :s AND sequencia = :seq "
                 "FOR UPDATE"), {k: valores[k] for k in ("c", "s", "seq")},
        ).scalar_one()
        return tel_id, False


def atualizar_comunicacao(conn, valores):
    conn.execute(text("UPDATE controladores SET ultima_comunicacao = :r WHERE id = :c "
                      "AND (ultima_comunicacao IS NULL OR ultima_comunicacao < :r)"),
                 {k: valores[k] for k in ("c", "r")})


@app.post("/api/v1/controladores/<int:cid>/telemetrias")
@exige_token("TOKEN_SIMULADOR")
def receber_telemetria(cid):
    valores = ler_quadro(cid, ler_corpo(), agora())
    with engine.begin() as conn:
        buscar_controlador(conn, cid, bloquear=True)
        tel_id, novo = gravar_quadro(conn, valores)
        if novo:
            atualizar_comunicacao(conn, valores)
        linha = conn.execute(text("SELECT * FROM telemetrias WHERE id = :id"), {"id": tel_id}).mappings().one()
    return responder(telemetria_dict(linha), 201 if novo else 200, raiz="telemetria")


def assinatura_lote(valores):
    """Identidade do conteúdo, excluindo o carimbo de recebimento gerado pelo servidor."""
    reais = {"tin", "ref", "u", "dist", "turu", "tamb", "ruido"}
    normalizados = [{k: (0.0 + float(v) if k in reais and v is not None else v)
                     for k, v in q.items() if k != "r"} for q in valores]
    dados = json.dumps(normalizados, sort_keys=True, default=iso, separators=(",", ":"))
    return sha256(dados.encode()).hexdigest()


def quadros_do_lote(conn, lote):
    return conn.execute(text("SELECT * FROM telemetrias WHERE controlador_id = :c AND sessao_id = :s "
                             "AND sequencia BETWEEN :seq AND :fim ORDER BY sequencia"),
                        {"c": lote["controlador_id"], "s": lote["sessao_id"],
                         "seq": lote["primeira_sequencia"],
                         "fim": lote["primeira_sequencia"] + TAMANHO_LOTE - 1}).mappings().all()


@app.post("/api/v1/controladores/<int:cid>/telemetrias/lote")
@exige_token("TOKEN_SIMULADOR")
def receber_lote(cid):
    quadros = ler_corpo().get("quadros")
    if not isinstance(quadros, list) or len(quadros) != TAMANHO_LOTE:
        raise ErroAPI(400, "o lote deve conter cinco quadros")
    recebido = agora()
    valores = [ler_quadro(cid, quadro, recebido) for quadro in quadros]
    primeiro = valores[0]
    for i, v in enumerate(valores):
        if (v["s"] != primeiro["s"] or v["seq"] != primeiro["seq"] + i
                or v["ts"] != primeiro["ts"] + i * TS_TELEMETRIA_S
                or (i and v["m"] < valores[i - 1]["m"])):
            raise ErroAPI(400, "os quadros devem ser passos consecutivos da mesma sessão")
        tem_clima = v["turu"] is not None and v["met_em"] is not None
        if (v["ruido"] is None or v["tamb"] is None or v["met_estado"] is None
                or (v["met_estado"] == "base" and (v["turu"] is not None or v["met_em"] is not None))
                or (v["met_estado"] != "base" and not tem_clima)):
            raise ErroAPI(400, "quadro sem ruído ou com metadados meteorológicos inconsistentes")
    assinatura = assinatura_lote(valores)
    chaves = {k: primeiro[k] for k in ("c", "s", "seq")}
    with engine.begin() as conn:
        # Serializa a identidade por controlador inclusive contra a rota de quadros unitários.
        buscar_controlador(conn, cid, bloquear=True)
        lote = conn.execute(text("SELECT * FROM lotes_telemetria WHERE controlador_id = :c AND sessao_id = :s "
                                 "AND primeira_sequencia = :seq"), chaves).mappings().first()
        if lote:
            if not compare_digest(lote["conteudo_sha256"], assinatura):
                raise ErroAPI(409, "lote com a mesma chave e conteúdo diferente")
            ids = [q["id"] for q in quadros_do_lote(conn, lote)]
            return responder({"lote_id": lote["id"], "ids": ids, "novos": 0}, raiz="lote")
        ids = []
        for v in valores:
            tel_id, novo = gravar_quadro(conn, v)
            if not novo:
                raise ErroAPI(409, "lote sobrepõe passos já gravados; nada foi alterado")
            ids.append(tel_id)
        lote_id = conn.execute(text("INSERT INTO lotes_telemetria (controlador_id, sessao_id, primeira_sequencia, "
                                    "recebido_em, conteudo_sha256) VALUES (:c, :s, :seq, :r, :sha)"),
                               {**chaves, "r": recebido, "sha": assinatura}).lastrowid
        atualizar_comunicacao(conn, valores[-1])
    return responder({"lote_id": lote_id, "ids": ids, "novos": len(ids)}, 201, raiz="lote")


@app.get("/api/v1/controladores/<int:cid>/telemetrias/lote")
def consultar_lote(cid):
    with engine.connect() as conn:
        buscar_controlador(conn, cid)
        lote = conn.execute(text("SELECT * FROM lotes_telemetria WHERE controlador_id = :c ORDER BY id DESC LIMIT 1"),
                            {"c": cid}).mappings().first()
        linhas = quadros_do_lote(conn, lote) if lote else []
    return responder({"lote_id": lote["id"] if lote else None,
                      "quadros": [telemetria_dict(l) for l in linhas]}, raiz="lote")


# ------------------------------------------- item 5: listas com filtro
@app.get("/api/v1/controladores/<int:cid>/comandos")
def listar_comandos(cid):
    limite, offset = paginacao()
    filtros, params = ["controlador_id = :c"], {"c": cid}
    if request.args.get("tipo"):
        filtros.append("tipo = :tipo")
        params["tipo"] = request.args["tipo"]
    if request.args.get("estado"):
        if request.args["estado"] not in ESTADOS_COMANDO:
            raise ErroAPI(400, "estado deve ser um de: " + ", ".join(sorted(ESTADOS_COMANDO)))
        filtros.append("estado = :estado")
        params["estado"] = request.args["estado"]
    if request.args.get("inicio"):
        filtros.append("solicitado_em >= :inicio")
        params["inicio"] = ler_iso(request.args["inicio"], "inicio")
    if request.args.get("fim"):
        filtros.append("solicitado_em < :fim")
        params["fim"] = ler_iso(request.args["fim"], "fim")
    where = " AND ".join(filtros)

    with engine.begin() as conn:
        buscar_controlador(conn, cid)
        expirar_pendentes(conn)
        total = conn.execute(text(f"SELECT COUNT(*) FROM comandos WHERE {where}"), params).scalar_one()
        linhas = conn.execute(
            text(f"SELECT * FROM comandos WHERE {where} ORDER BY id DESC LIMIT :lim OFFSET :off"),
            {**params, "lim": limite, "off": offset},
        ).mappings().all()
    return responder({"total": total, "limite": limite, "offset": offset,
                      "itens": [comando_dict(l) for l in linhas]}, raiz="comandos")


@app.get("/api/v1/controladores/<int:cid>/telemetrias")
def listar_telemetrias(cid):
    limite, offset = paginacao()
    ordem = request.args.get("ordem", "cronologica")
    if ordem not in ("cronologica", "recentes"):
        raise ErroAPI(400, "ordem deve ser cronologica ou recentes")
    ordenar = "medido_em DESC, id DESC" if ordem == "recentes" else "medido_em, id"
    filtros, params = ["controlador_id = :c"], {"c": cid}
    if request.args.get("inicio"):
        filtros.append("medido_em >= :inicio")
        params["inicio"] = ler_iso(request.args["inicio"], "inicio")
    if request.args.get("fim"):
        filtros.append("medido_em < :fim")
        params["fim"] = ler_iso(request.args["fim"], "fim")
    if request.args.get("sentido"):
        if request.args["sentido"] not in SENTIDOS:
            raise ErroAPI(400, "sentido deve ser resfriar, aquecer ou parado")
        filtros.append("sentido = :sentido")
        params["sentido"] = request.args["sentido"]
    where = " AND ".join(filtros)

    with engine.connect() as conn:
        buscar_controlador(conn, cid)
        total = conn.execute(text(f"SELECT COUNT(*) FROM telemetrias WHERE {where}"), params).scalar_one()
        linhas = conn.execute(
            text(f"SELECT * FROM telemetrias WHERE {where} ORDER BY {ordenar} LIMIT :lim OFFSET :off"),
            {**params, "lim": limite, "off": offset},
        ).mappings().all()
    return responder({"total": total, "limite": limite, "offset": offset,
                      "itens": [telemetria_dict(l) for l in linhas]}, raiz="telemetrias")


# -------------------------------------- item 4: webservice de terceiro
def _resumir_previsao(bruto):
    h = bruto["hourly"]
    temps = [t for t in h["temperature_2m"] if t is not None]
    chuvas = [p for p in h["precipitation"] if p is not None]
    if not temps:
        raise ValueError("previsão sem temperaturas")
    t_min, t_max = min(temps), max(temps)
    alerta = "frio" if t_min <= 2 else "calor" if t_max >= 25 else None
    horas = [
        {"hora_local": hora, "temperatura_c": t, "umidade_pct": u, "chuva_mm": p}
        for hora, t, u, p in zip(h["time"], h["temperature_2m"], h["relative_humidity_2m"], h["precipitation"])
    ]
    return t_min, t_max, round(sum(chuvas), 1), alerta, horas


def obter_previsao():
    """Previsão de Urupema: do cache (tabela previsoes, até 30 min) ou da Open-Meteo.

    Devolve (resposta bruta, horário da consulta, veio_do_cache). Erros viram 502/504.
    """
    limite_cache = agora() - timedelta(minutes=CACHE_PREVISAO_MIN)
    with engine.connect() as conn:
        cache = conn.execute(
            text("SELECT * FROM previsoes WHERE consultado_em >= :t ORDER BY id DESC LIMIT 1"),
            {"t": limite_cache},
        ).mappings().first()
    if cache:
        bruto = json.loads(cache["resposta_json"])
        try:
            condicao_atual(bruto)
        except ErroAPI:
            pass  # cache antigo, sem current, ou condição vencida: atualiza agora
        else:
            return bruto, cache["consultado_em"], True

    try:
        r = requests.get(OPEN_METEO_URL, params=OPEN_METEO_PARAMS, timeout=5)
        r.raise_for_status()
        bruto = r.json()
        t_min, t_max, chuva, _, _ = _resumir_previsao(bruto)      # valida antes de gravar
        condicao_atual(bruto)
    except requests.Timeout:
        raise ErroAPI(504, "Open-Meteo não respondeu a tempo")
    except (requests.RequestException, ValueError, KeyError, TypeError):
        raise ErroAPI(502, "resposta inválida ou falha ao consultar a Open-Meteo")
    consultado_em = agora()
    with engine.begin() as conn:
        conn.execute(
            text("INSERT INTO previsoes (consultado_em, latitude, longitude, t_min_24h_c, t_max_24h_c, "
                 "chuva_24h_mm, resposta_json) VALUES (:c, :lat, :lon, :tmin, :tmax, :chuva, :j)"),
            {"c": consultado_em, "lat": URUPEMA["latitude"], "lon": URUPEMA["longitude"],
             "tmin": t_min, "tmax": t_max, "chuva": chuva, "j": json.dumps(bruto)},
        )
    return bruto, consultado_em, False


def condicao_atual(bruto):
    """Temperatura modelada a 2 m e seu timestamp UTC, não o horário do HTTP."""
    try:
        atual = bruto["current"]
        temperatura = atual["temperature_2m"]
        if (type(temperatura) not in (int, float) or not -50 <= temperatura <= 60
                or bruto["current_units"]["temperature_2m"] != "°C"):
            raise ValueError("temperatura inválida")
        local = datetime.fromisoformat(atual["time"])
        instante = local - timedelta(seconds=bruto["utc_offset_seconds"])
        idade = agora() - instante
        if not timedelta(0) <= idade <= timedelta(minutes=IDADE_MAX_METEOROLOGIA_MIN):
            raise ValueError("condição atual fora da janela")
        return float(temperatura), instante
    except (KeyError, TypeError, ValueError, OverflowError) as e:
        raise ErroAPI(502, "condição atual inválida, indisponível ou vencida") from e


def ultima_previsao_salva():
    """Última previsão gravada nas últimas PREVISAO_RESERVA_MAX_H horas, ou None.

    Só para exibição em /previsao quando a Open-Meteo falha; o ambiente do
    simulador não usa isto (ele tem a própria contingência).
    """
    limite = agora() - timedelta(hours=PREVISAO_RESERVA_MAX_H)
    with engine.connect() as conn:
        linha = conn.execute(
            text("SELECT * FROM previsoes WHERE consultado_em >= :t ORDER BY id DESC LIMIT 1"),
            {"t": limite},
        ).mappings().first()
    if not linha:
        return None
    try:
        bruto = json.loads(linha["resposta_json"])
        _resumir_previsao(bruto)
    except (ValueError, KeyError, TypeError):
        return None
    return bruto, linha["consultado_em"]


@app.get("/api/v1/previsao")
def previsao():
    desatualizada, motivo = False, None
    try:
        bruto, consultado_em, do_cache = obter_previsao()
        t_agora, instante_utc = condicao_atual(bruto)
        hora_atual = (instante_utc + timedelta(seconds=bruto["utc_offset_seconds"])).strftime("%Y-%m-%dT%H:%M")
    except ErroAPI as e:
        if e.status not in (502, 504):
            raise
        reserva = ultima_previsao_salva()
        if reserva is None:
            raise
        bruto, consultado_em = reserva
        do_cache, desatualizada, motivo = True, True, e.mensagem
        atual = bruto.get("current") or {}
        t_agora, hora_atual = atual.get("temperature_2m"), atual.get("time")
    t_min, t_max, chuva, alerta, horas = _resumir_previsao(bruto)
    return responder({
        "local": "Urupema/SC",
        **URUPEMA,
        "fonte": FONTE_PREVISAO,
        "consultado_em": iso(consultado_em),
        "do_cache": do_cache,
        "desatualizada": desatualizada,
        "motivo": motivo,
        "temperatura_atual_c": t_agora,
        "hora_atual_local": hora_atual,
        "janela_horas": 24,
        "t_min_24h_c": t_min,
        "t_max_24h_c": t_max,
        "chuva_24h_mm": chuva,
        "alerta": alerta,
        "horas": horas,
    }, raiz="previsao")


@app.get("/api/v1/controladores/<int:cid>/ambiente")
def ambiente(cid):
    """Base meteorológica; o simulador sorteia o ruído e publica o ambiente por passo."""
    with engine.connect() as conn:
        ctrl = buscar_controlador(conn, cid)
        dist, _ = pulso_atual(conn, ctrl, ultima_medicao(conn, cid))
    bruto, consultado_em, do_cache = obter_previsao()
    t_uru, instante_utc = condicao_atual(bruto)
    instante = instante_utc + timedelta(seconds=bruto["utc_offset_seconds"])
    return responder({
        "controlador_id": cid,
        "temperatura_urupema_c": t_uru,
        "meteorologia_em": iso(instante_utc),
        "hora_local_referencia": instante.strftime("%Y-%m-%dT%H:%M"),
        "disturbio_c": dist,
        "temperatura_ambiente_c": round(t_uru + dist, 2),
        "temperatura_base_c": T_BASE,
        "fonte": FONTE_PREVISAO,
        "consultado_em": iso(consultado_em),
        "do_cache": do_cache,
    }, raiz="ambiente")


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=False)
