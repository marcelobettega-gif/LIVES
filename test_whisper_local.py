"""Testes sem acesso à rede, instalação de pacotes ou download dos pesos."""
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import legendas_youtube as yt
import transcrever_live_fabio as app
import whisper_local as local

INFO = {"id": "lvDJlvo6A7I", "live_status": "was_live", "upload_date": "20261223"}
TEXTO = yt.formatar((i * 5, f"Agora vamos comentar os resultados desta empresa, parte {i}.")
                    for i in range(60))


class OrdemDasFontes(unittest.TestCase):
    def setUp(self):
        pasta = tempfile.TemporaryDirectory()
        self.addCleanup(pasta.cleanup)
        self.saida = Path(pasta.name) / "atual.txt"
        self.enterContext(patch.multiple(
            app, OUTPUT_FILE=self.saida, WHISPER_LOCAL=True, FORCE_RETRANSCRIBE=True,
            WAIT_BETWEEN_CYCLES=0, MAX_PROVIDER_CYCLES=2,
        ))
        self.whisper = self.enterContext(patch.object(local, "transcrever", return_value=TEXTO))

    @patch.object(app, "FONTES_DIRETAS", [("teste", lambda info: None)])
    def test_so_apos_esgotar_os_dois_ciclos_dos_seis_sites(self):
        pagina = MagicMock()
        abrir = pagina.context.new_page.return_value.goto
        abrir.side_effect = TimeoutError
        app.processar(pagina, INFO)
        self.assertEqual(abrir.call_count, 2 * len(app.PROVEDORES))
        self.whisper.assert_called_once_with(INFO)
        campos, texto = app.arquivo_atual()
        self.assertEqual(campos["SOURCE"], local.FONTE)
        self.assertEqual(campos["PUBLISHED_DATE"], "2026-12-23")
        self.assertEqual(texto, TEXTO)

    def test_legenda_ou_site_valido_dispensa_whisper(self):
        for fonte in ("youtube-transcript-api", "youtube-transcript.io"):
            with patch.object(app, "try_all_providers", return_value=(TEXTO, fonte)):
                app.processar(None, INFO)
        self.whisper.assert_not_called()

    @patch.object(app, "try_all_providers", return_value=(None, None))
    def test_nao_substitui_transcricao_valida_do_mesmo_video(self, _):
        app.save_transcript(INFO, TEXTO, "youtube-transcript.io")
        original = self.saida.read_bytes()
        app.processar(None, INFO)
        self.whisper.assert_not_called()
        self.assertEqual(self.saida.read_bytes(), original)

    @patch.object(app, "try_all_providers", return_value=(None, None))
    def test_erro_ou_texto_invalido_preserva_video_anterior(self, _):
        app.save_transcript({"id": "A"*11, "upload_date": "20261218"}, TEXTO, "yt-dlp")
        original = self.saida.read_bytes()
        self.whisper.side_effect = [RuntimeError("sem áudio"), "curto", ""]
        for _ in range(3):
            with self.assertRaises(RuntimeError):
                app.processar(None, INFO)
            self.assertEqual(self.saida.read_bytes(), original)


class AudioLocal(unittest.TestCase):
    @patch.object(yt, "YoutubeDL")
    def test_apenas_audio_do_video_correto(self, classe):
        with tempfile.TemporaryDirectory() as nome:
            pasta = Path(nome)
            arquivo = pasta / "audio.webm"
            arquivo.write_bytes(b"teste")
            extrair = classe.return_value.__enter__.return_value.extract_info
            extrair.return_value = {**INFO, "duration": 10265,
                                    "requested_downloads": [{"filepath": str(arquivo)}]}
            self.assertEqual(local.baixar_audio(INFO["id"], pasta), (arquivo, 10265))
            extrair.assert_called_once_with(yt.url_video(INFO["id"]), download=True)
            opcoes = classe.call_args.args[0]
            self.assertTrue(opcoes["noplaylist"])
            self.assertFalse(opcoes["skip_unavailable_fragments"])
            self.assertIn("bestaudio[language^=pt]", opcoes["format"])
            filtro = opcoes["match_filter"]
            self.assertIsNone(filtro(INFO))
            self.assertTrue(filtro({**INFO, "id": "B"*11}))
            for estado in yt.PENDENTES:
                self.assertTrue(filtro({**INFO, "live_status": estado}))

    @patch.object(local.subprocess, "run")
    def test_timeout_remove_audio_parcial(self, rodar):
        def expirar(cmd, **kwargs):
            self.pasta = Path(cmd[2])
            (self.pasta / "audio.webm.part").touch()
            raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

        rodar.side_effect = expirar
        with self.assertRaisesRegex(RuntimeError, "limite"):
            local.transcrever(INFO)
        self.assertFalse(self.pasta.exists())

    def test_cpu_pt_horarios_absolutos_e_rejeicao_de_audio_incompleto(self):
        classe = MagicMock()
        modelo = classe.return_value
        modelo.transcribe.return_value = ([SimpleNamespace(start=5, text="Olá")], None)
        blocos = [range(600 * local.TAXA)] * 17 + [range(65 * local.TAXA)]
        with patch.dict("sys.modules", {"faster_whisper": SimpleNamespace(WhisperModel=classe)}), \
                patch.object(local, "blocos", return_value=blocos):
            texto = local.reconhecer("teste", 10265)
            self.assertEqual(texto.splitlines()[-1], "02:50:05 Olá")
            self.assertEqual(classe.call_args.kwargs["device"], "cpu")
            self.assertEqual(classe.call_args.kwargs["compute_type"], "int8")
            self.assertEqual(modelo.transcribe.call_args.kwargs["language"], "pt")
            with self.assertRaisesRegex(RuntimeError, "incompleto"):
                local.reconhecer("teste", 11000)


if __name__ == "__main__":
    unittest.main()
