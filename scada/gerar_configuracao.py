"""Gera scada/irrigaweb-scada.json: configuração do SCADA-LTS para importar em Import/Export.

Contém a fonte HTTP Retriever, os pontos lidos de GET /api/v1/controladores/1, os detectores
de evento de cada ponto e a Watch list. A importação cria ou atualiza pelos XIDs, sem tocar
em outras fontes do SCADA.

Uso: python scada/gerar_configuracao.py [URL da API]
     (padrão: http://host.docker.internal:5000/api/v1/controladores/1)
"""
import json
import sys
from pathlib import Path

URL = sys.argv[1] if len(sys.argv) > 1 else "http://host.docker.internal:5000/api/v1/controladores/1"
NUM = r"(-?\d+(?:\.\d+)?)"


def regex(campo, padrao=NUM):
    return f'"{campo}"\\s*:\\s*{padrao}'


def detector(xid, tipo, alias, nivel, limite=None, duracao_s=0):
    d = {"xid": xid, "type": tipo, "alarmLevel": nivel, "alias": alias}
    if limite is not None:
        d["limit"] = limite
    if tipo in ("HIGH_LIMIT", "LOW_LIMIT", "NO_CHANGE", "NO_UPDATE"):
        d.update({"durationType": "SECONDS", "duration": duracao_s})
    return d


def ponto(xid, nome, campo, unidade, sufixo, detectores, padrao=NUM):
    return {
        "xid": xid,
        "name": nome,
        "dataSourceXid": "DS_WASABI_API",
        "deviceName": "API IrrigaWeb Wasabi",
        "enabled": True,
        "pointLocator": {"dataType": "NUMERIC", "ignoreIfMissing": False, "timeFormat": "",
                         "timeRegex": "", "valueFormat": "", "valueRegex": regex(campo, padrao)},
        "eventDetectors": detectores,
        "engineeringUnits": unidade,
        "textRenderer": {"type": "PLAIN", "suffix": sufixo},
        "eventTextRenderer": {"type": "EVENT_NONE"},
        "chartRenderer": None, "chartColour": None, "description": None,
        "loggingType": "ON_CHANGE", "tolerance": 0.0,
        "intervalLoggingPeriodType": "MINUTES", "intervalLoggingPeriod": 15, "intervalLoggingType": "INSTANT",
        "purgeStrategy": "PERIOD", "purgeType": "YEARS", "purgePeriod": 1, "purgeValuesLimit": 100,
        "defaultCacheSize": 1,
        "discardExtremeValues": False,
    }


PONTOS = [
    ponto("DP_WASABI_TIN", "Temperatura da água (simulada)", "tin_c", "DEGREES_CELSIUS", " °C", [
        detector("PED_TIN_ALTA", "HIGH_LIMIT", "Água quente para o wasabi (> 20 °C)", "URGENT", 20),
        detector("PED_TIN_BAIXA", "LOW_LIMIT", "Água fria demais (< 8 °C)", "URGENT", 8),
        detector("PED_TIN_CONGELADA", "NO_CHANGE",
                 "Telemetria congelada: Tin sem variar por 60 s (simulador parado?)", "CRITICAL", duracao_s=60),
    ]),
    ponto("DP_WASABI_REF", "Referência aplicada", "referencia_aplicada_c", "DEGREES_CELSIUS", " °C", [
        detector("PED_REF_ALTERADA", "POINT_CHANGE", "Referência alterada por comando do operador", "INFORMATION"),
    ]),
    ponto("DP_WASABI_TENSAO", "Tensão no Peltier", "u_v", "VOLTS", " V", [
        detector("PED_TENSAO_RESFRIANDO", "HIGH_LIMIT", "Tensão elevada resfriando (> +10 V)", "URGENT", 10),
        detector("PED_TENSAO_AQUECENDO", "LOW_LIMIT", "Tensão elevada aquecendo (< -10 V)", "URGENT", -10),
    ]),
    ponto("DP_WASABI_PWM", "PWM Peltier (0-255)", "pwm_0_255", "NO_UNITS", "", [
        detector("PED_PWM_SATURACAO", "HIGH_LIMIT", "Peltier perto da saturação (PWM > 230)", "INFORMATION", 230),
    ], padrao=r"(\d+)"),
    ponto("DP_WASABI_TAMB", "Temperatura ambiente simulada (base + ruído + pulso)", "temperatura_ambiente_c",
          "DEGREES_CELSIUS", " °C", [
              detector("PED_TAMB_QUENTE", "HIGH_LIMIT", "Ambiente quente (> 30 °C)", "INFORMATION", 30),
              detector("PED_TAMB_GEADA", "LOW_LIMIT", "Risco de geada no ambiente (< 3 °C)", "URGENT", 3),
          ]),
]

CONFIG = {
    "dataSources": [{
        "xid": "DS_WASABI_API",
        "type": "HTTP_RETRIEVER",
        "name": "API IrrigaWeb Wasabi",
        "enabled": True,
        "url": URL,
        "updatePeriodType": "SECONDS",
        "updatePeriods": 10,
        "timeoutSeconds": 5,
        "retries": 2,
        "staticHeaders": [],
        # Falha ao ler a API e erro de leitura de um valor também geram alarme
        "alarmLevels": {"DATA_RETRIEVAL_FAILURE": "URGENT", "PARSE_EXCEPTION": "URGENT"},
        "reactivation": {"sleep": False, "type": 0, "value": 1},
        "stop": False,
    }],
    "dataPoints": PONTOS,
    "watchLists": [{
        "xid": "WL_899070",
        "name": "IrrigaWeb Wasabi",
        "user": "admin",
        "dataPoints": ["DP_WASABI_TIN", "DP_WASABI_REF", "DP_WASABI_TENSAO", "DP_WASABI_PWM", "DP_WASABI_TAMB"],
        "sharingUsers": [],
    }],
}

destino = Path(__file__).with_name("irrigaweb-scada.json")
destino.write_text(json.dumps(CONFIG, ensure_ascii=False, indent=2), encoding="utf-8")
print(f"{len(PONTOS)} pontos, {sum(len(p['eventDetectors']) for p in PONTOS)} detectores -> {destino}")
