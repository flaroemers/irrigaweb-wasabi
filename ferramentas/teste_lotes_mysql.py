"""Regressões de contrato; somente no MySQL descartável de ferramentas/ensaio_mysql.sh."""
import copy
import json
import os
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

BASE = 'http://127.0.0.1:15000/api/v1'
CTRL = '/controladores/1'
QUADRO = CTRL + '/telemetrias'
LOTE = QUADRO + '/lote'


def chamar(rota, corpo=None, papel='SIMULADOR'):
    headers = {'Accept': 'application/json'}
    if corpo is not None:
        headers.update({'Content-Type': 'application/json',
                        'Authorization': 'Bearer ' + os.environ['TOKEN_' + papel]})
    req = urllib.request.Request(BASE + rota, data=None if corpo is None else json.dumps(corpo).encode(), headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        return e.code, json.load(e)


def quadros(sessao, primeiro=1, idade_s=0, **extras):
    ts = datetime.now(timezone.utc) - timedelta(seconds=idade_s)
    return [dict(sessao_id=sessao, sequencia=s, tempo_simulado_s=10*s,
                 medido_em=ts.isoformat(timespec='seconds'), tin_c=14, referencia_c=15, u_v=0,
                 pwm_0_255=0, sentido='parado', fator_tempo=1, disturbio_c=0,
                 disturbio_restante_s=0, temperatura_ambiente_c=22.25, ruido_ambiente_c=.25,
                 meteorologia_estado='base') | extras for s in range(primeiro, primeiro+5)]


@unittest.skipUnless(os.environ.get('IRRIGAWEB_QA_DESCARTAVEL') == '1', 'requer instância MySQL de ensaio')
class TesteLotesMySQL(unittest.TestCase):
    def post(self, rota, corpo, codigo, papel='SIMULADOR'):
        status, dado = chamar(rota, corpo, papel)
        self.assertEqual(status, codigo, dado)
        return dado

    def test_reenvio_identico_e_divergente(self):
        lote = {'quadros': quadros('qa-reenvio')}
        novo = self.post(LOTE, lote, 201)
        repetido = self.post(LOTE, lote, 200)
        self.assertEqual(repetido['ids'], novo['ids'])
        divergente = copy.deepcopy(lote)
        divergente['quadros'][2]['tin_c'] = 15
        self.post(LOTE, divergente, 409)
        self.assertEqual(len(chamar(LOTE)[1]['quadros']), 5)

    def test_sobreposicao_faz_rollback_sem_misturar_lote_e_quadro_unitario(self):
        a = quadros('qa-sobreposicao', 5)
        criado = self.post(LOTE, {'quadros': a}, 201)
        self.post(LOTE, {'quadros': quadros('qa-sobreposicao', 1)}, 409)
        self.post(QUADRO, quadros('qa-sobreposicao', 1)[0], 201)  # passo novo: rollback não deixou resíduo
        recuperado = chamar(LOTE)[1]
        self.assertEqual([q['id'] for q in recuperado['quadros']], criado['ids'])
        self.assertEqual(recuperado['lote_id'], criado['lote_id'])

    def test_pulso_novo_nao_e_substituido_por_historico_e_idade_e_da_coleta(self):
        antigos = quadros('qa-pulso-antigo', idade_s=85)
        cmd = self.post(CTRL + '/comandos', {'tipo': 'aplicar_disturbio', 'parametros': {'disturbio_c': 3}}, 201, 'OPERADOR')
        self.post(f"/comandos/{cmd['id']}/eventos", {'estado': 'aplicado'}, 201)
        self.post(LOTE, {'quadros': antigos}, 201)
        ctrl = chamar(CTRL)[1]
        self.assertEqual(ctrl['disturbio_c'], 3)
        self.assertEqual(ctrl['disturbio_restante_s'], 3600)
        self.assertGreaterEqual(ctrl['idade_s'], 85)
        self.assertEqual(ctrl['comunicacao'], 'atrasada')
        terminado = quadros('qa-pulso-atual', pulso_comando_id=cmd['id'])
        self.post(LOTE, {'quadros': terminado}, 201)
        ctrl = chamar(CTRL)[1]
        self.assertEqual((ctrl['disturbio_c'], ctrl['disturbio_restante_s']), (0, 0))
        self.assertEqual(ctrl['comunicacao'], 'ok')
        self.assertEqual(ctrl['pulso_comando_id'], cmd['id'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
