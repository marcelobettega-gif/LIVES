"""Último recurso para vídeos públicos. O áudio fica na pasta temporária do job."""
import logging
import os
import re
import subprocess
import sys
from itertools import chain
from pathlib import Path
from tempfile import TemporaryDirectory

from yt_dlp.utils import DownloadError

import legendas_youtube as yt

FONTE = "whisper-local (faster-whisper small, pt)"
REVISAO = "536b0662742c02347bc0e980a01041f333bce120"  # Systran/faster-whisper-small
TAXA = 16_000
LIMITE_SEGUNDOS = 75 * 60


def baixar_audio(video_id, pasta):
    def filtrar(item, *, incomplete=False):
        if item.get("is_live") or item.get("live_status") in yt.PENDENTES:
            return "Transmissão em andamento ou agendada."
        if not incomplete and item.get("id") != video_id:
            return "O vídeo não corresponde à seleção."

    # Uma nova extração obtém URLs vigentes, inclusive para os formatos DASH/HLS.
    opcoes = {
        "noplaylist": True, "quiet": True, "noprogress": True, "no_warnings": True,
        # Não publicar links temporários assinados do áudio no log do repositório.
        "logger": logging.Logger("yt-dlp-audio", level=logging.CRITICAL),
        "js_runtimes": yt.OPCOES["js_runtimes"],
        "format": "bestaudio[language^=pt]/bestaudio",
        "match_filter": filtrar,
        "outtmpl": str(pasta / "audio.%(ext)s"),
        "socket_timeout": 20, "retries": 2, "fragment_retries": 2,
        "skip_unavailable_fragments": False,
    }
    try:
        with yt.YoutubeDL(opcoes) as ydl:
            dados = ydl.extract_info(yt.url_video(video_id), download=True)
    except DownloadError as exc:
        if "sign in" in str(exc).lower():
            raise RuntimeError("O YouTube exige login ou verificação para o áudio.") from None
        raise RuntimeError("O yt-dlp não conseguiu obter o áudio completo.") from None
    if not dados or filtrar(dados):
        raise RuntimeError("Vídeo indisponível ou diferente do selecionado.")
    faixas = dados.get("requested_downloads") or []
    if len(faixas) != 1 or not faixas[0].get("filepath"):
        raise RuntimeError("O YouTube não forneceu uma faixa de áudio.")
    audio = Path(faixas[0]["filepath"])
    if audio.parent != pasta or not audio.is_file() or not audio.stat().st_size:
        raise RuntimeError("O arquivo de áudio não foi concluído.")
    return audio, dados.get("duration")


def blocos(audio, segundos=600):
    """Decodifica em mono a 16 kHz sem carregar a live inteira na memória."""
    import av

    conversor = av.AudioResampler(format="fltp", layout="mono", rate=TAXA,
                                 frame_size=segundos * TAXA)
    with av.open(str(audio)) as entrada:
        # None descarrega o último bloco, inclusive se ele tiver menos de 10 min.
        for quadro in chain(entrada.decode(audio=0), [None]):
            for convertido in conversor.resample(quadro):
                yield convertido.to_ndarray()[0]


def reconhecer(audio, duracao):
    from faster_whisper import WhisperModel

    modelo = WhisperModel("small", revision=REVISAO, device="cpu", compute_type="int8",
                          cpu_threads=min(4, os.cpu_count() or 1), use_auth_token=False)
    falas = []
    amostras = 0
    for bloco in blocos(audio):
        trechos, _ = modelo.transcribe(
            bloco, language="pt", task="transcribe", vad_filter=True,
            beam_size=3, condition_on_previous_text=False, temperature=0.0,
        )
        inicio = amostras / TAXA
        falas.extend((inicio + t.start, t.text) for t in trechos if t.text.strip())
        amostras += len(bloco)
        print(f"Whisper local: {amostras / TAXA / 60:.1f} min de áudio processados.", flush=True)
    if duracao and amostras / TAXA + 5 < duracao:
        raise RuntimeError("Áudio incompleto em relação à duração anunciada.")
    return yt.formatar(falas)


def transcrever(info):
    video_id = info["id"]
    if (not re.fullmatch(r"[\w-]{11}", video_id, re.ASCII)
            or info.get("is_live") or info.get("live_status") in yt.PENDENTES):
        raise ValueError("Vídeo inválido, agendado ou ainda ao vivo.")
    # O processo pai remove até downloads parciais se o filho expirar ou falhar.
    with TemporaryDirectory(prefix="lives-") as pasta:
        try:
            subprocess.run(
                [sys.executable, __file__, pasta, video_id, str(info.get("duration") or 0)],
                check=True, timeout=LIMITE_SEGUNDOS,
            )
        except subprocess.TimeoutExpired:
            raise RuntimeError("Whisper local excedeu o limite de 75 minutos.") from None
        except subprocess.CalledProcessError:
            raise RuntimeError("Falha no Whisper local. Veja a etapa indicada no log.") from None
        return (Path(pasta) / "texto.txt").read_text(encoding="utf-8")


def executar(pasta, video_id, duracao):
    print("Whisper local: obtendo o áudio público do vídeo selecionado.", flush=True)
    audio, segundos = baixar_audio(video_id, pasta)
    # A instalação só ocorre no runner, após um download válido. O pip reaproveita
    # a instalação nos canais seguintes. O modelo também é compartilhado no job.
    if os.getenv("GITHUB_ACTIONS") == "true":
        requisitos = Path(__file__).with_name("requirements-whisper.txt")
        subprocess.run([sys.executable, "-m", "pip", "install", "--quiet", "-r", str(requisitos)],
                       check=True, timeout=300)
    print("Whisper local: transcrevendo em português na CPU.", flush=True)
    texto = reconhecer(audio, max(segundos or 0, duracao))
    (pasta / "texto.txt").write_text(texto, encoding="utf-8")


if __name__ == "__main__":
    executar(Path(sys.argv[1]), sys.argv[2], float(sys.argv[3]))
