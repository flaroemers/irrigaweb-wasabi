"""Regressões locais: python -m unittest discover -s ferramentas -p 'teste_passos*.py'."""
import math
import random
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from requests import HTTPError, Response, Timeout

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'simulador'))
import simulador as sim
from modelo_pi import ControladorSimulado, TS


class TestePassos(unittest.TestCase):
    def test_fila_descarta_so_lote_invalido_e_avanca(self):
        fila = sim.LotesTelemetria()
        for seq in range(1, 11):
            fila.adicionar({'sequencia': seq})
        r = Response()
        r.status_code = 422
        erro = HTTPError(response=r)
        with patch.object(sim, 'enviar_lote', side_effect=[erro, None]) as enviar:
            enviar_pronto = getattr(fila, 'enviar_pronto', None)
            self.assertIsNotNone(enviar_pronto, 'a fila deve decidir por lote se repete ou avança')
            self.assertEqual(enviar_pronto(), 0)
            self.assertEqual(fila.prontos[0][0]['sequencia'], 6)
            self.assertEqual(enviar_pronto(), 0)
            self.assertFalse(fila.prontos)
            self.assertEqual(enviar.call_count, 2)

    def test_fila_retem_lote_original_em_indisponibilidade_e_token_invalido(self):
        fila = sim.LotesTelemetria()
        for seq in range(1, 6):
            fila.adicionar({'sequencia': seq})
        quadro = fila.prontos[0]
        r = Response()
        r.status_code = 401
        with patch.object(sim, 'enviar_lote', side_effect=[Timeout(), HTTPError(response=r), None]) as enviar:
            enviar_pronto = getattr(fila, 'enviar_pronto', None)
            self.assertIsNotNone(enviar_pronto, 'a fila deve manter a mesma amostra ao repetir')
            self.assertGreater(enviar_pronto(), 0)
            self.assertGreater(enviar_pronto(), 0)
            self.assertIs(fila.prontos[0], quadro)
            self.assertEqual(enviar_pronto(), 0)
            self.assertTrue(all(c.args[0] is quadro for c in enviar.call_args_list))

    def test_ruido_independente_limitado_antes_do_modelo(self):
        amb = sim.Ambiente(2, 100000)
        amb.urupema_c = 17.0
        ctrl = ControladorSimulado(t_base=sim.T_BASE, ref_c=13)
        rng = random.Random(17)
        amostras = []
        for _ in range(3000):
            amb.avancar(ctrl, rng=rng)
            amostras.append(amb.ruido_c)
            self.assertAlmostEqual(ctrl.desvio_ambiente_c, 19 + amb.ruido_c - sim.T_BASE)
        self.assertLessEqual(max(map(abs, amostras)), 1)
        self.assertGreater(max(amostras), .99)
        self.assertLess(min(amostras), -.99)
        media = sum(amostras) / len(amostras)
        self.assertLess(abs(media), .04)
        cov = sum((a - media) * (b - media) for a, b in zip(amostras, amostras[1:])) / len(amostras)
        self.assertLess(abs(cov), .03)

    def test_cinco_quadros_sao_snapshots_e_retentativa_nao_os_altera(self):
        lote = sim.LotesTelemetria()
        amb = sim.Ambiente(0, 0)
        ctrl = ControladorSimulado(t_base=sim.T_BASE, ref_c=13)
        relogio = sim.Relogio(1)
        rng = random.Random(9)
        for i in range(6):
            lote.adicionar(sim.executar_passo(ctrl, relogio, amb, rng=rng))
            if i < 4:
                self.assertFalse(lote.prontos)
        quadros = lote.prontos[0]
        self.assertEqual([q['sequencia'] for q in quadros], list(range(1, 6)))
        self.assertEqual([q['tempo_simulado_s'] for q in quadros], [TS * i for i in range(1, 6)])
        self.assertEqual(len({q['ruido_ambiente_c'] for q in quadros}), 5)
        self.assertTrue(all(q['meteorologia_estado'] == 'base' for q in quadros))
        self.assertTrue(all(math.isclose(q['temperatura_ambiente_c'], sim.T_BASE + q['ruido_ambiente_c'], abs_tol=.001)
                            for q in quadros))
        relogio.mudar_fator(60)
        for _ in range(4):
            lote.adicionar(sim.executar_passo(ctrl, relogio, amb, rng=rng))
        self.assertEqual([q['sequencia'] for q in lote.prontos[1]], list(range(6, 11)))
        self.assertEqual(lote.prontos[0], quadros)
        self.assertEqual([q['fator_tempo'] for q in lote.prontos[1]], [1, 60, 60, 60, 60])

    def test_falha_no_clima_marca_valor_retido_ou_base(self):
        amb = sim.Ambiente(0, 0)
        amb.urupema_c = 11
        amb.meteorologia_em = '2026-11-30T14:00:00Z'
        amb.marcar_indisponivel()
        self.assertEqual(amb.meteorologia_estado, 'retida')
        self.assertEqual(amb.urupema_c, 11)
        novo = sim.Ambiente(0, 0)
        novo.marcar_indisponivel()
        self.assertEqual(novo.meteorologia_estado, 'base')
        self.assertEqual(novo.tamb_c, sim.T_BASE)
