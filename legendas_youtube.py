"""Descoberta, metadados e legendas públicas. Nenhuma mídia é baixada."""
import html
import json
import re
from datetime import date, datetime
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from requests import Session
from youtube_transcript_api import YouTubeTranscriptApi
from yt_dlp import YoutubeDL

FUSO = ZoneInfo("America/Sao_Paulo")
IDIOMAS = ("pt-BR", "pt", "pt-PT")
ENCERRADAS = {"was_live", "post_live"}
PENDENTES = {"is_upcoming", "is_live"}
OPCOES = {
    "quiet": True,
    "no_warnings": True,
    "skip_download": True,
    "socket_timeout": 12,
    "retries": 1,
    "extractor_retries": 1,
    "ignore_no_formats_error": True,
    "js_runtimes": {"node": {}, "deno": {}},
    "extractor_args": {"youtube": {"skip": ["hls", "dash", "translated_subs"]}},
}


def url_video(video_id):
    return f"https://www.youtube.com/watch?v={video_id}"


def listar_canal(url, live):
    """A aba /streams ou /videos já está em ordem de publicação, sem corte por idade."""
    with YoutubeDL({**OPCOES, "extract_flat": "in_playlist", "playlistend": 40}) as ydl:
        canal = ydl.extract_info(url, download=False)
        ids = []
        for item in canal.get("entries") or ():
            if not item or not re.fullmatch(r"[\w-]{11}", item.get("id") or "", re.ASCII):
                continue
            estado = item.get("live_status")
            if estado in PENDENTES or item.get("is_live") or "/shorts/" in (item.get("url") or ""):
                continue
            if live and estado not in ENCERRADAS and not (not estado and item.get("duration")):
                continue
            if item["id"] not in ids:
                ids.append(item["id"])
        return ids


def data_publicacao(info):
    """A data de início da live prevalece sobre a de cadastro da transmissão."""
    for campo in ("release_timestamp", "timestamp"):
        if info.get(campo):
            return datetime.fromtimestamp(info[campo], FUSO).date()
    for campo in ("release_date", "upload_date"):
        if info.get(campo):
            try:
                return date.fromisoformat(info[campo])
            except ValueError:
                pass
    return None


def metadados(video_id):
    with YoutubeDL({**OPCOES, "noplaylist": True}) as ydl:
        info = ydl.extract_info(url_video(video_id), download=False, process=False)
        if not info or info.get("id") != video_id:
            raise ValueError("ID de vídeo divergente ou ausente")
        return info


def selecionar(ids, live):
    """Confere datas dos primeiros candidatos para evitar destaques antigos.

    Se o YouTube ocultar a data, preserva a ordem da aba. Uma falha de acesso
    aos metadados nunca escolhe por si só um vídeo mais antigo.
    """
    hoje = datetime.now(FUSO).date()
    candidatos = []
    for video_id in ids:
        try:
            info = metadados(video_id)
        except Exception as exc:
            print(f"Metadados indisponíveis para {video_id} ({type(exc).__name__}).")
            info = {"id": video_id}
        estado = info.get("live_status")
        if estado in PENDENTES or info.get("is_live") or (live and estado == "not_live"):
            continue
        dia = data_publicacao(info)
        if dia and dia > hoje:
            continue
        if not dia:
            if not candidatos:
                return info
            break
        candidatos.append(info)
        if len(candidatos) == 3:
            break
    # max conserva a ordem da aba se houver duas transmissões no mesmo dia.
    return max(candidatos, key=data_publicacao, default=None)


class SessaoComPrazo(Session):
    def request(self, *args, **kwargs):
        kwargs.setdefault("timeout", (5, 15))
        return super().request(*args, **kwargs)


def formatar(segmentos):
    linhas = []
    for inicio, fala in segmentos:
        texto = " ".join(html.unescape(fala).split())
        if not texto:
            continue
        horas, resto = divmod(int(inicio), 3600)
        minutos, segundos = divmod(resto, 60)
        linhas.append(f"{horas:02}:{minutos:02}:{segundos:02} {texto}")
    return "\n".join(linhas)


def via_api(info):
    with SessaoComPrazo() as sessao:
        api = YouTubeTranscriptApi(http_client=sessao)
        legenda = api.fetch(info["id"], languages=IDIOMAS)
        if legenda.video_id != info["id"]:
            raise ValueError("A legenda pertence a outro vídeo")
        return formatar((s.start, s.text) for s in legenda)


def texto_json3(dados):
    return formatar(
        (evento["tStartMs"] / 1000, "".join(s.get("utf8", "") for s in evento["segs"]))
        for evento in dados["events"] if evento.get("segs") and "tStartMs" in evento
    )


def via_yt_dlp(info):
    """Prioriza legendas manuais, depois automáticas em português, sem tradução."""
    if "subtitles" not in info and "automatic_captions" not in info:
        atual = metadados(info["id"])
        if atual.get("live_status") in PENDENTES or atual.get("is_live"):
            return None
        info = atual
    with YoutubeDL(OPCOES.copy()) as ydl:
        tentadas = set()
        for tipo in ("subtitles", "automatic_captions"):
            opcoes = info.get(tipo) or {}
            for idioma in (*[f"{i}-orig" for i in IDIOMAS], *IDIOMAS):
                for faixa in opcoes.get(idioma, []):
                    url = faixa.get("url") or ""
                    if faixa.get("ext") != "json3" or url in tentadas or "tlang=" in url:
                        continue
                    destino = urlsplit(url)
                    host = destino.hostname or ""
                    if destino.scheme != "https" or not (host == "youtube.com" or host.endswith(".youtube.com")):
                        continue
                    tentadas.add(url)
                    try:
                        with ydl.urlopen(url) as resposta:
                            texto = texto_json3(json.load(resposta))
                        if texto:
                            return texto
                    except Exception as exc:
                        # URLs de legenda têm parâmetros temporários. Nunca os escreva no log.
                        print(f"Legenda {tipo}/{idioma} indisponível ({type(exc).__name__}).")
    return None
