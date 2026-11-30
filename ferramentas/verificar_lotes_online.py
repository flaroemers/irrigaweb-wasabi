"""Verifica o serviço em execução, sem credenciais e sem criar telemetria de teste."""
import argparse
import json
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta


def consultar(base, rota, *, xml=False):
    req = urllib.request.Request(base + rota, headers={"Accept": "application/xml" if xml else "application/json"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return ET.fromstring(r.read()) if xml else json.load(r)


def checar_lote(quadros):
    assert len(quadros) == 5, "não há cinco passos no último lote"
    assert len({q['sessao_id'] for q in quadros}) == 1, "sessões misturadas"
    assert len({q['recebido_em'] for q in quadros}) == 1, "horário de gravação inconsistente"
    horario = [datetime.fromisoformat(q['medido_em']) for q in quadros]
    assert horario == sorted(horario), "horários de coleta fora de ordem"
    for i, q in enumerate(quadros):
        assert q['sequencia'] == quadros[0]['sequencia'] + i
        assert q['tempo_simulado_s'] == quadros[0]['tempo_simulado_s'] + 10 * i
        assert -1 <= q['ruido_ambiente_c'] <= 1
        assert q['meteorologia_estado'] in ('atual', 'retida', 'base')
        if q['meteorologia_estado'] != 'base':
            assert abs(q['temperatura_ambiente_c'] - q['temperatura_urupema_c']
                       - q['disturbio_c'] - q['ruido_ambiente_c']) <= .051
            assert q['meteorologia_em'].endswith('Z')
            if q['meteorologia_estado'] == 'atual':
                idade = horario[i] - datetime.fromisoformat(q['meteorologia_em'])
                assert timedelta(seconds=-10) <= idade <= timedelta(minutes=47)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('url', nargs='?', default='http://localhost:5000')
    p.add_argument('--aguardar', type=int, default=65, help='espera máxima em segundos pelo próximo lote')
    a = p.parse_args()
    base = a.url.rstrip('/') + '/api/v1'
    rota = '/controladores/1/telemetrias/lote'
    assert consultar(base, '/health')['banco'] == 'ok'
    ambiente = consultar(base, '/controladores/1/ambiente')
    assert ambiente['meteorologia_em'].endswith('Z')
    print(f"Clima atual no serviço: {ambiente['temperatura_urupema_c']:.1f} °C, válido em {ambiente['meteorologia_em']}", flush=True)
    req = urllib.request.Request(base + rota, data=b'{}', method='POST', headers={'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            raise AssertionError(f'POST sem token retornou {r.status}')
    except urllib.error.HTTPError as e:
        assert e.code == 401, e.code
    prazo = time.monotonic() + a.aguardar
    anterior = None
    while time.monotonic() <= prazo:
        lote = consultar(base, rota)
        quadros = lote['quadros']
        if quadros:
            assert isinstance(lote['lote_id'], int) and lote['lote_id'] > 0
            checar_lote(quadros)
            ultimo = quadros[-1]
            if anterior is None or ultimo['sessao_id'] != anterior['sessao_id']:
                anterior = ultimo
                print(f"Lote #{lote['lote_id']}: passos {quadros[0]['sequencia']}–{ultimo['sequencia']}, gravado em {ultimo['recebido_em']}", flush=True)
            elif ultimo['id'] > anterior['id']:
                assert ultimo['sequencia'] == anterior['sequencia'] + 5
                assert len(consultar(base, rota, xml=True).findall('./quadros/item')) == 5
                print(f"Lote #{lote['lote_id']}: passos {quadros[0]['sequencia']}–{ultimo['sequencia']}, gravado em {ultimo['recebido_em']}")
                print('OK: MySQL via API, dois lotes novos/distintos por sessão, ruído, UTC, XML e POST sem token = 401.')
                return
        time.sleep(.4 if anterior and anterior['fator_tempo'] == 60 else 2)
    raise SystemExit('Nenhum par de lotes válidos e sucessivos dentro do prazo.')


if __name__ == '__main__':
    main()
