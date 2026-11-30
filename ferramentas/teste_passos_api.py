"""Valida a fronteira HTTP sem alterar o banco da instância em execução."""
import os
import sys
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'api'))
with patch.dict(os.environ, {'DATABASE_URL': 'sqlite://'}):
    import app as api


class TesteAPI(unittest.TestCase):
    def setUp(self):
        self.client = api.app.test_client()
        self.url = '/api/v1/controladores/1/telemetrias/lote'

    def test_escrita_sem_configuracao_fica_fechada(self):
        with patch.dict(api.app.config, {'TOKEN_OPERADOR': ''}):
            r = self.client.post('/api/v1/controladores/1/comandos', json={})
        self.assertEqual(r.status_code, 401)

    def test_lote_incompleto_nao_chega_ao_sql(self):
        with patch.dict(api.app.config, {'TOKEN_SIMULADOR': 'fixture'}), patch.object(api, 'engine') as db:
            r = self.client.post(self.url, json={'quadros': [{}] * 4},
                                 headers={'Authorization': 'Bearer fixture'})
            db.begin.assert_not_called()
        self.assertEqual(r.status_code, 400, r.get_json())

    def test_condicao_atual_usa_current_e_recusa_valor_vencido(self):
        dado = {'utc_offset_seconds': -10800, 'current': {'time': '2026-11-30T11:00', 'temperature_2m': 18.1},
                'current_units': {'temperature_2m': '°C'}}
        with patch.object(api, 'agora', return_value=datetime(2026, 11, 30, 14, 13)):
            t, instante = api.condicao_atual(dado)
        self.assertEqual(t, 18.1)
        self.assertEqual(instante.isoformat(), '2026-11-30T14:00:00')
        with patch.object(api, 'agora', return_value=datetime(2026, 11, 30, 15)):
            with self.assertRaises(api.ErroAPI):
                api.condicao_atual(dado)
