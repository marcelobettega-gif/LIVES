"""Casos do workflow com respostas locais, sem consultar serviços nem alterar os TXT."""
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from youtube_transcript_api import FetchedTranscript, FetchedTranscriptSnippet

import legendas_youtube as yt
import transcrever_live_fabio as app


ID = "lvDJlvo6A7I"
INFO = {"id": ID, "upload_date": "20241223"}
FALA = "Hoje vamos conferir os dados do mercado e os preços de fechamento."
TEXTO = yt.formatar((i * 5, FALA) for i in range(60))


class Selecao(unittest.TestCase):
    @patch.object(yt, "YoutubeDL")
    def test_canal_ignora_agendadas_em_andamento_e_shorts(self, classe):
        ydl = classe.return_value.__enter__.return_value
        ydl.extract_info.return_value = {"entries": [
            {"id": "A" * 11, "live_status": "is_upcoming"},
            {"id": "B" * 11, "live_status": "is_live"},
            {"id": "C" * 11, "url": "/shorts/" + "C" * 11},
            {"id": ID, "live_status": "was_live"},
        ]}
        self.assertEqual(yt.listar_canal("canal/streams", True), [ID])
        ydl.extract_info.assert_called_once_with("canal/streams", download=False)

    @patch.object(yt, "metadados")
    def test_destaque_antigo_e_live_sem_corte_de_idade(self, obter):
        itens = {
            "antigo": {"id": "antigo", "upload_date": "20241209"},
            "agora": {"id": "agora", "live_status": "is_live"},
            "futuro": {"id": "futuro", "upload_date": "29990101"},
            ID: INFO,
        }
        obter.side_effect = itens.get
        self.assertEqual(yt.selecionar(itens, True), INFO)

    @patch.object(yt, "metadados", side_effect=TimeoutError)
    def test_sem_data_preserva_ordem_e_nao_inventa_publicacao(self, _):
        atual = yt.selecionar([ID, "anterior"], False)
        self.assertEqual(atual["id"], ID)
        self.assertIsNone(yt.data_publicacao(atual))

    def test_cartoes_do_youtube(self):
        self.assertTrue(app.is_future_card("Programado para amanhã"))
        self.assertFalse(app.looks_like_completed_live("AO VIVO 554 assistindo há 2 horas"))
        self.assertTrue(app.looks_like_completed_live("AO VIVO | BTG Transmitido há 4 dias"))

    def test_data_de_inicio_no_fuso_de_sao_paulo(self):
        info = {**INFO, "release_timestamp": 1735689600}
        self.assertEqual(yt.data_publicacao(info).isoformat(), "2024-12-31")


class Legendas(unittest.TestCase):
    @patch.object(yt.YouTubeTranscriptApi, "fetch")
    def test_api_em_portugues_com_tempo_sem_abrir_sites(self, fetch):
        fetch.return_value = FetchedTranscript(
            [FetchedTranscriptSnippet(FALA, i * 5, 5) for i in range(60)], ID, "Português", "pt", True)
        self.assertEqual(app.try_all_providers(None, INFO), (TEXTO, "youtube-transcript-api"))
        fetch.assert_called_once_with(ID, languages=yt.IDIOMAS)

    @patch.object(yt.YouTubeTranscriptApi, "fetch", side_effect=TimeoutError)
    @patch.object(yt.YoutubeDL, "urlopen")
    def test_json3_automatico_apos_falha_da_api(self, abrir, _):
        url = "https://www.youtube.com/api/timedtext?lang=pt&fmt=json3"
        info = {**INFO, "automatic_captions": {"pt-orig": [{"ext": "json3", "url": url}]}}
        eventos = [{"tStartMs": i * 5000, "segs": [{"utf8": FALA}]} for i in range(60)]
        abrir.return_value = io.BytesIO(json.dumps({"events": eventos}).encode())
        self.assertEqual(app.try_all_providers(None, info), (TEXTO, "yt-dlp"))
        abrir.assert_called_once_with(url)

    def test_segmentos_json3_em_live_longa(self):
        eventos = [{}, {"tStartMs": 0, "segs": [{"utf8": "\n"}]},
                   {"tStartMs": 10265000, "segs": [{"utf8": "Alta "}, {"utf8": "&amp; baixa"}]}]
        self.assertEqual(yt.texto_json3({"events": eventos}), "02:51:05 Alta & baixa")

    @patch.object(app, "FONTES_DIRETAS", [("teste", lambda info: "curta")])
    @patch.object(app, "baixar_alternativo", return_value=FALA * 80)
    def test_exportacao_site_quando_legenda_invalida(self, exportar):
        texto, fonte = app.try_all_providers(MagicMock(), INFO)
        self.assertEqual(fonte, "youtube-transcript.io")
        self.assertIn(FALA, texto)
        exportar.assert_called_once()


class Arquivos(unittest.TestCase):
    def setUp(self):
        pasta = tempfile.TemporaryDirectory()
        self.addCleanup(pasta.cleanup)
        self.arquivo = Path(pasta.name) / "atual.txt"
        config = patch.multiple(app, OUTPUT_FILE=self.arquivo, FORCE_RETRANSCRIBE=True,
                                WHISPER_LOCAL=False)
        config.start()
        self.addCleanup(config.stop)
        app.save_transcript(INFO, TEXTO, "yt-dlp", "2024-12-24T00:00:00-03:00")
        self.original = self.arquivo.read_bytes()

    @patch.object(app, "try_all_providers", return_value=(TEXTO, "yt-dlp"))
    def test_identica_nao_altera_horario(self, _):
        app.processar(None, INFO)
        self.assertEqual(self.arquivo.read_bytes(), self.original)

    @patch.object(app, "try_all_providers", return_value=(None, None))
    def test_falha_preserva_arquivo(self, _):
        with self.assertRaises(RuntimeError):
            app.processar(None, {"id": "D" * 11, "upload_date": "20241226"})
        self.assertEqual(self.arquivo.read_bytes(), self.original)

    @patch.object(app, "try_all_providers")
    def test_nao_substitui_por_publicacao_anterior(self, obter):
        with self.assertRaises(RuntimeError):
            app.processar(None, {"id": "E" * 11, "upload_date": "20241218"})
        obter.assert_not_called()
        self.assertEqual(self.arquivo.read_bytes(), self.original)


if __name__ == "__main__":
    unittest.main()
