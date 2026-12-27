import os
import re
import time
from datetime import date, datetime
from pathlib import Path
from time import monotonic
from types import SimpleNamespace
from urllib.parse import urlsplit

from playwright.sync_api import TimeoutError as PlaywrightTimeout, sync_playwright

import legendas_youtube as yt
import whisper_local


# =============================================================================
# CONFIGURAÇÃO POR VARIÁVEIS DE AMBIENTE
# =============================================================================

CHANNEL_NAME = os.getenv("CHANNEL_NAME", "Fabio Adriano").strip()
CHANNEL_URL = os.getenv(
    "CHANNEL_URL",
    "https://www.youtube.com/@fabioadriano/streams",
).strip()
CONTENT_KIND = os.getenv("CONTENT_KIND", "live").strip().lower()  # live | video
OUTPUT_FILE = Path(os.getenv("OUTPUT_FILE", "ultima_live.txt").strip())

# Estratégia de descoberta do conteúdo no canal.
# - latest: vídeo publicado ou transmissão encerrada mais recente.
# - btg_latest_completed: última live encerrada do BTG, sem limite de dias.
DISCOVERY_MODE = os.getenv("DISCOVERY_MODE", "latest").strip().lower()

FORCE_RETRANSCRIBE = os.getenv("FORCE_RETRANSCRIBE", "0").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}

# Prazo para cada exportação manual nos sites de reserva.
TRANSCRIPT_WAIT_SECONDS = int(os.getenv("TRANSCRIPT_WAIT_SECONDS", "150"))

# Os ciclos se aplicam apenas aos sites. O Whisper local entra uma única vez.
MAX_PROVIDER_CYCLES = int(os.getenv("MAX_PROVIDER_CYCLES", "2"))
WAIT_BETWEEN_CYCLES = int(os.getenv("WAIT_BETWEEN_CYCLES", "20"))
WHISPER_LOCAL = os.getenv("WHISPER_LOCAL") == "1"

# Validação mínima da transcrição.
MIN_TRANSCRIPT_LENGTH = 2000
MIN_TRANSCRIPT_WORDS = 300
MIN_TIMESTAMP_COUNT = 3

BAD_MESSAGES = (
    "transcript not available",
    "no transcript available",
    "transcript unavailable",
    "unable to generate transcript",
    "could not generate transcript",
    "video unavailable",
    "this video is unavailable",
    "captcha",
    "cloudflare",
    "502 bad gateway",
    "503 service unavailable",
)

PAGE_FOOTERS = (
    "Works on any YouTube video.",
    "Read another video",
    "ONE EMAIL, NO SPAM",
    "Get transcripts by email",
)


def normalize_channel_url(url: str) -> str:
    url = (url or "").strip()
    url = url.replace("https://m.youtube.com", "https://www.youtube.com")
    url = url.replace("http://m.youtube.com", "https://www.youtube.com")
    return url


CHANNEL_URL = normalize_channel_url(CHANNEL_URL)


# =============================================================================
# UTILIDADES
# =============================================================================

def extract_video_id(url: str):
    patterns = (
        r"/live/([A-Za-z0-9_-]{11})",
        r"[?&]v=([A-Za-z0-9_-]{11})",
        r"youtu\.be/([A-Za-z0-9_-]{11})",
    )

    for pattern in patterns:
        match = re.search(pattern, url or "")
        if match:
            return match.group(1)

    return None


def count_timestamps(text: str) -> int:
    """Conta timestamp em linha isolada OU na mesma linha da fala.

    Aceita, por exemplo:
        05:19
        Fala galera...

    e também:
        05:19 Fala galera...
    """
    if not text:
        return 0

    return len(
        re.findall(
            r"(?m)^\s*\d{1,2}:\d{2}(?::\d{2})?(?:\s+|$)",
            text,
        )
    )


def normalize_whitespace(text: str) -> str:
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{4,}", "\n\n\n", text)
    return text.strip()


def strip_page_chrome(text: str) -> str:
    """Remove o máximo possível de interface sem cortar a transcrição."""
    if not text:
        return ""

    text = normalize_whitespace(text)

    # O 2outube costuma colocar um marcador TRANSCRIPT antes do conteúdo.
    transcript_marker = re.search(r"(?mi)^\s*TRANSCRIPT\s*$", text)
    if transcript_marker:
        text = text[transcript_marker.start():]

    # Corta rodapés/promos conhecidos, quando presentes.
    end_positions = []
    for marker in PAGE_FOOTERS:
        pos = text.find(marker)
        if pos >= 0:
            end_positions.append(pos)

    if end_positions:
        text = text[: min(end_positions)]

    junk_lines = {
        "Copy",
        "Download ▾",
        "Batch ▾",
        "NEXT VIDEO",
        "Open transcript",
        "Share",
        "Search",
        "Batch",
        "YouTube",
        "?",
        "1×",
        "×",
    }

    cleaned_lines = []
    for line in text.splitlines():
        if line.strip() in junk_lines:
            continue
        cleaned_lines.append(line)

    return normalize_whitespace("\n".join(cleaned_lines))


def validate_transcript(text: str) -> bool:
    """Aceita transcrições grandes e reais; rejeita página de erro/interface."""
    if not text:
        return False

    text = normalize_whitespace(text)

    if re.search(r'(?i)<!doctype|<html\b|<script\b|<style\b', text):
        return False

    if len(text) < MIN_TRANSCRIPT_LENGTH:
        return False

    words = re.findall(r"\b\w+\b", text, flags=re.UNICODE)
    if len(words) < MIN_TRANSCRIPT_WORDS:
        return False

    lower = text.lower()
    if any(message in lower for message in BAD_MESSAGES):
        return False

    timestamp_count = count_timestamps(text)
    has_transcript_marker = bool(re.search(r"(?mi)^\s*TRANSCRIPT\s*$", text))

    # Caso principal: transcript com timestamps, inclusive quando o horário
    # aparece na mesma linha da fala.
    if timestamp_count >= MIN_TIMESTAMP_COUNT:
        return True

    # Fallback para sites que devolvem texto corrido, mas mantêm o marcador
    # explícito de transcrição e quantidade grande de palavras.
    if has_transcript_marker and len(words) >= 500:
        return True

    return False


def prepare_transcript(text: str):
    text = strip_page_chrome(text)
    return text if validate_transcript(text) else None


def arquivo_atual():
    if not OUTPUT_FILE.exists():
        return {}, ""
    header, _, body = OUTPUT_FILE.read_text(encoding="utf-8", errors="ignore").partition("\n\n")
    campos = dict(linha.split(": ", 1) for linha in header.splitlines() if ": " in linha)
    return campos, body.strip()


def resumo(info, resultado):
    destino = os.getenv("GITHUB_STEP_SUMMARY")
    if not destino:
        return
    if info:
        dia = yt.data_publicacao(info) or "data não confirmada"
        referencia = f"[{info['id']}]({yt.url_video(info['id'])}) · {dia}"
    else:
        referencia = "vídeo não identificado"
    with open(destino, "a", encoding="utf-8") as arquivo:
        arquivo.write(f"- **{CHANNEL_NAME}** · {referencia} · {resultado}\n")


# =============================================================================
# DESCOBERTA DO ÚLTIMO VÍDEO/LIVE
# =============================================================================

# Marcadores de conteúdo futuro/agendado observados em português e inglês.
# "programado" é especialmente importante no BTG: o YouTube mostra várias
# lives futuras no topo da aba /streams.
FUTURE_MARKERS = (
    "programado",
    "programada",
    "agendado",
    "agendada",
    "estreia em",
    "estreia marcada",
    "em breve",
    "começa em",
    "comeca em",
    "scheduled",
    "upcoming",
    "premiere",
    "premieres",
)


def candidate_selectors():
    # Só cards da aba do canal. Links destacados no cabeçalho podem ser antigos.
    return (
        'ytd-rich-item-renderer a[href*="/live/"], ytd-rich-item-renderer a[href*="/watch?v="], '
        'ytd-grid-video-renderer a[href*="/live/"], ytd-grid-video-renderer a[href*="/watch?v="], '
        'ytd-rich-grid-renderer yt-lockup-view-model a[href*="/watch?v="], '
        'ytd-rich-grid-renderer yt-lockup-view-model a[href*="/live/"]',
    )


def normalize_for_match(text: str) -> str:
    """Normaliza texto do card para comparações robustas em PT/EN."""
    import unicodedata

    text = (text or "").lower()
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = re.sub(r"\s+", " ", text).strip()
    return text


def get_card_for_link(link):
    """Tenta subir do <a> para o card completo do vídeo/live."""
    candidates = (
        "xpath=ancestor::ytd-rich-item-renderer[1]",
        "xpath=ancestor::ytd-grid-video-renderer[1]",
        "xpath=ancestor::ytd-video-renderer[1]",
        "xpath=ancestor::ytd-rich-grid-media[1]",
        "xpath=ancestor::yt-lockup-view-model[1]",
    )

    for selector in candidates:
        try:
            card = link.locator(selector)
            if card.count() > 0:
                return card
        except Exception:
            continue

    return None


def collect_card_text(link) -> str:
    """Reúne texto visível + atributos úteis do card.

    Em algumas versões do YouTube, "Programado para..." ou "Transmitido há..."
    aparece em aria-label/title e não necessariamente em text_content().
    """
    parts = []
    card = get_card_for_link(link)

    try:
        txt = (card.text_content(timeout=3000) if card is not None else "") or ""
        if txt:
            parts.append(txt)
    except Exception:
        pass

    # Atributos do próprio link.
    for attr in ("aria-label", "title"):
        try:
            value = link.get_attribute(attr)
            if value:
                parts.append(value)
        except Exception:
            pass

    # Atributos de elementos internos do card (título, badges, metadata).
    if card is not None:
        try:
            nodes = card.locator('[aria-label], [title]')
            for i in range(min(nodes.count(), 30)):
                node = nodes.nth(i)
                for attr in ("aria-label", "title"):
                    try:
                        value = node.get_attribute(attr)
                        if value:
                            parts.append(value)
                    except Exception:
                        pass
        except Exception:
            pass

    return normalize_whitespace("\n".join(parts))


def is_future_card(card_text: str) -> bool:
    normalized = normalize_for_match(card_text)
    return any(normalize_for_match(marker) in normalized for marker in FUTURE_MARKERS)


def em_andamento(card_text):
    text = normalize_for_match(card_text)
    # "AO VIVO" faz parte do título até nas reprises do BTG.
    in_progress = (
        "assistindo", "watching now", "started streaming", "streaming now",
        "transmitindo", "transmissao iniciada", "iniciou a transmissao",
        "comecou a transmitir", "comecou a ser transmitid", "comecou ha",
        "ao vivo agora", "live now", "em andamento",
    )
    return any(marker in text for marker in in_progress)


def looks_like_completed_live(card_text: str) -> bool:
    """Reconhece uma reprise na aba /streams, mesmo sem data em dias."""
    text = normalize_for_match(card_text)
    if em_andamento(card_text):
        return False

    if re.search(r"transmitid[oa] (?:ao vivo )?(?:ha|em|ontem|hoje)\b|foi transmitid[oa]|streamed\b", text):
        return True
    if "ao vivo ha " in text:
        return False

    # Alguns cards trazem apenas a data relativa, sem "Transmitido".
    completed = (
        r"(?:live|transmissao) encerrada|stream ended",
        r"\b(?:ontem|yesterday)\b",
        r"\bha \d+ (?:segundos?|minutos?|horas?|dias?|semanas?|mes(?:es)?|anos?|seg|min|h|sem)\b",
        r"\b\d+ (?:second|minute|hour|day|week|month|year)s? ago\b",
    )
    return any(re.search(pattern, text) for pattern in completed)


def discover_candidates(page, max_links=140):
    """Coleta candidatos únicos mantendo a ordem em que aparecem no canal."""
    candidates = []
    found_ids = set()

    for selector in candidate_selectors():
        links = page.locator(selector)
        count = links.count()

        for i in range(min(count, max_links)):
            try:
                link = links.nth(i)
                href = link.get_attribute("href")
                if not href or "/shorts/" in href:
                    continue

                video_id = extract_video_id(href)
                if not video_id or video_id in found_ids:
                    continue

                found_ids.add(video_id)
                card_text = collect_card_text(link)

                candidates.append(
                    {
                        "video_id": video_id,
                        "card_text": card_text,
                    }
                )
            except Exception as exc:
                print(f"Aviso ao analisar candidato {i}: {exc}")

    return candidates


def find_latest_content(page):
    live = CONTENT_KIND == "live" or DISCOVERY_MODE in {"btg_latest_completed", "btg_recent_completed"}
    print(f"Buscando no canal {CHANNEL_URL} ({DISCOVERY_MODE})")
    try:
        ids = yt.listar_canal(CHANNEL_URL, live)
    except Exception as exc:
        print(f"Listagem do yt-dlp indisponível ({type(exc).__name__}).")
        ids = []
    info = yt.selecionar(ids, live)
    if not info:
        print("Consultando a aba do canal pelo navegador.")
        page.goto(CHANNEL_URL, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(7000)
        ids = []
        for item in discover_candidates(page):
            card = item["card_text"]
            if is_future_card(card) or em_andamento(card):
                continue
            if live and not looks_like_completed_live(card):
                continue
            ids.append(item["video_id"])
        info = yt.selecionar(ids, live)
    if not info:
        raise RuntimeError(f"Nenhum conteúdo concluído encontrado em {CHANNEL_URL}.")

    dia = yt.data_publicacao(info)
    titulo = " ".join((info.get("title") or "").split())[:160]
    print(f"Vídeo selecionado: {info['id']} | {titulo} | data: {dia or 'não confirmada'}")
    if not dia:
        print(f"::warning::{CHANNEL_NAME}: data não confirmada. Verifique {info['id']} antes da análise.")
    else:
        idade = (datetime.now(yt.FUSO).date() - dia).days
        if idade >= 7:
            print(f"::warning::{CHANNEL_NAME}: conteúdo de {dia} ({idade} dias). Não há corte por idade.")
    return info


# Fallback por exportação TXT ou cópia integral nos seis sites.


def find_visible_input(page):
    selectors = (
        'input[type="url"]',
        'input[name*="url"]',
        'input[id*="url"]',
        'input[placeholder*="YouTube"]',
        'input[placeholder*="youtube"]',
        'input[placeholder*="Paste"]',
        'input[placeholder*="paste"]',
        'input[type="text"]',
    )

    for selector in selectors:
        try:
            locator = page.locator(selector)
            for i in range(locator.count()):
                candidate = locator.nth(i)
                if candidate.is_visible():
                    return candidate
        except Exception:
            continue

    return None


def click_transcript_button(page):
    patterns = (
        re.compile(r"get\s+(free\s+)?transcript", re.I),
        re.compile(r"generate\s+transcript", re.I),
        re.compile(r"transcribe", re.I),
        re.compile(r"gerar\s+transcri", re.I),
        re.compile(r"transcri", re.I),
    )

    for pattern in patterns:
        try:
            buttons = page.get_by_role("button", name=pattern)
            for i in range(buttons.count()):
                candidate = buttons.nth(i)
                if candidate.is_visible():
                    candidate.click(timeout=15000)
                    return True
        except Exception:
            pass

    try:
        submits = page.locator('button[type="submit"], input[type="submit"]')
        for i in range(submits.count()):
            candidate = submits.nth(i)
            if candidate.is_visible():
                candidate.click(timeout=15000)
                return True
    except Exception:
        pass

    return False


PROVEDORES = [
    ("youtube-transcript.io", "https://www.youtube-transcript.io/", r"Paste your Youtube video link here", r"^Extract transcript$"),
    ("tubetranscript.com", "https://tubetranscript.com/", None, None),
    ("2outube.com", "https://2outube.com/", None, None),
    ("youtubetotranscript.com", "https://youtubetotranscript.com/", r"Paste YouTube URL here", r"^Get Free Transcript$"),
    ("youtube-transcript.ai", "https://youtube-transcript.ai/", r"Paste YouTube URL or video ID", r"^Get Transcript$"),
    ("yytranscript.ai", "https://yytranscript.ai/", r"(paste|enter).*(url|link|video)", r"^(get|generate|extract|fetch) (the )?transcript$"),
]

RESTRICAO = re.compile(r"daily (limit|quota) (reached|exceeded)|(?:limit|quota) (?:has been )?(?:reached|exceeded)|(?:out of|no more|insufficient) (?:credits|tokens)|upgrade to (?:continue|unlock)|(?:sign|log) in to (?:continue|unlock|download|view)|verify (?:that )?you(?:'re| are) human|access denied|too many requests|install (?:our|the) (?:browser )?extension (?:to|for)", re.I)
PREVIA = re.compile(r"(?:transcript preview|preview only|partial transcript|unlock (?:the )?full transcript|(?:get|download|read) the full (?:version|transcript) (?:by|with|[-–—])|showing (?:only )?the first \d+ (?:seconds|minutes|lines)|\[truncated\])", re.I)
ERRO = re.compile(r"^(?:error[: ]|no (?:transcript|captions|subtitles)|transcript (?:not found|unavailable)|video (?:unavailable|private)|failed to|something went wrong)", re.I)


class RestricaoDoServico(Exception):
    pass


def validar(texto):
    texto = texto.strip()
    if (len(texto.split()) < 20 or "\0" in texto or
            re.match(r"^\s*(?:<!doctype|<html\b|[{[]\s*[\x22])", texto, re.I)
            or ERRO.match(texto) or PREVIA.search(texto) or RESTRICAO.search(texto)):
        raise ValueError("Exportação vazia, curta, parcial ou não identificada como transcrição.")
    return texto + "\n"


def visivel(loc):
    for item in loc.all()[:30]:
        if item.is_visible() and item.is_enabled():
            return item
    return None


def controle(pagina, regex):
    expressao = re.compile(regex, re.I)
    for role in ("button", "link", "menuitem", "option"):
        item = visivel(pagina.get_by_role(role, name=expressao))
        if item is not None:
            return item
    return None


def checar_resposta(resposta, pagina, dominio):
    host = urlsplit(pagina.url).hostname or ""
    if host != dominio and not host.endswith("." + dominio):
        raise RestricaoDoServico("Redirecionamento para outro domínio.")
    if resposta is not None and resposta.status in (401, 403, 429):
        raise RestricaoDoServico(f"HTTP {resposta.status}; serviço indisponível nesta execução.")
    if resposta is not None and not resposta.ok:
        raise ValueError(f"HTTP {resposta.status}.")


def checar_pagina(pagina):
    for item in pagina.get_by_role("dialog").all():
        if item.is_visible():
            msg = item.inner_text(timeout=2000)
            if RESTRICAO.search(msg) or re.search(r"sign in|log in|captcha|subscription|upgrade", msg, re.I):
                raise RestricaoDoServico("Serviço exige login, verificação ou assinatura.")
    if re.search(r"access denied|just a moment|attention required|too many requests", pagina.title(), re.I):
        raise RestricaoDoServico("Página de bloqueio ou verificação.")
    corpo = pagina.locator("body").inner_text(timeout=5000)
    if RESTRICAO.search(corpo):
        raise RestricaoDoServico("Limite, autenticação ou restrição informada pelo serviço.")
    if PREVIA.search(corpo):
        raise ValueError("A página informa que a transcrição está incompleta.")
    return corpo


def exportar(pagina, prazo, TimeoutError):
    while monotonic() < prazo:
        checar_pagina(pagina)
        txt = controle(pagina, r"^(?:download(?: as)? |export(?: as)? |save(?: as)? )?(?:\.?txt|plain text|text file)(?: \(\.txt\))?$")
        menu = controle(pagina, r"^(?:download(?: transcript)?|export(?: transcript)?|download options)$")
        if txt is None and menu is not None:
            # Alguns sites baixam diretamente; outros exibem opções.
            try:
                with pagina.expect_download(timeout=2500) as evento:
                    menu.click(timeout=4000)
                download = evento.value
                if not download.suggested_filename.lower().endswith(".txt"):
                    raise ValueError("Exportação não é TXT.")
                return validar(Path(download.path()).read_text(encoding='utf-8-sig'))
            except TimeoutError:
                txt = controle(pagina, r"^(?:download(?: as)? |export(?: as)? |save(?: as)? )?(?:\.?txt|plain text|text file)(?: \(\.txt\))?$")
        if txt is not None:
            try:
                with pagina.expect_download(timeout=12000) as evento:
                    txt.click(timeout=4000)
                download = evento.value
                if not download.suggested_filename.lower().endswith(".txt"):
                    raise ValueError("Exportação não é TXT.")
                return validar(Path(download.path()).read_text(encoding='utf-8-sig'))
            except TimeoutError:
                pass
        copiar = controle(pagina, r"^(?:copy (?:full )?transcript|copy (?:all )?text|copy transcript to clipboard|copy all|copy)$")
        if copiar is not None:
            # Ler apenas o conteúdo da área de transferência após o botão público.
            origin = "{0.scheme}://{0.netloc}".format(urlsplit(pagina.url))
            pagina.context.grant_permissions(["clipboard-read", "clipboard-write"], origin=origin)
            pagina.evaluate("navigator.clipboard.writeText('')")
            copiar.click(timeout=4000)
            pagina.wait_for_timeout(500)
            texto = pagina.evaluate("navigator.clipboard.readText()")
            return validar(texto)
        pagina.wait_for_timeout(1200)
    raise ValueError("Nenhum controle de exportação integral identificado no prazo.")


def baixar_alternativo(pagina, video, provedor, timeout, TimeoutError):
    dominio, inicio, placeholder, botao = provedor
    url = f"https://2outube.com/watch?v={video.id}" if dominio == "2outube.com" else inicio
    resposta = pagina.goto(url, wait_until="domcontentloaded", timeout=25000)
    checar_resposta(resposta, pagina, dominio)
    if placeholder:
        campo = pagina.get_by_placeholder(re.compile(placeholder, re.I)).first
        campo.fill(video.url_do_formulario, timeout=12000)
        pagina.get_by_role("button", name=re.compile(botao, re.I)).first.click(timeout=12000)
        pagina.wait_for_timeout(1500)
        checar_resposta(None, pagina, dominio)
    return exportar(pagina, monotonic() + timeout, TimeoutError)


FONTES_DIRETAS = (("youtube-transcript-api", yt.via_api), ("yt-dlp", yt.via_yt_dlp))


def try_all_providers(page, info):
    video_id = info["id"]
    for nome, obter in FONTES_DIRETAS:
        print(f"Tentando legendas em português com {nome}.", flush=True)
        try:
            texto = obter(info)
            if texto and validate_transcript(texto):
                return texto, nome
            print(f"{nome}: sem legenda em português ou conteúdo insuficiente.")
        except Exception as exc:
            print(f"{nome}: {type(exc).__name__}. Tentando a próxima fonte.")

    print("Legendas diretas indisponíveis. Tentando exportação pelos sites.")
    video = SimpleNamespace(id=video_id, url_do_formulario=yt.url_video(video_id))
    suspended = set()
    for cycle in range(1, MAX_PROVIDER_CYCLES + 1):
        for provider in PROVEDORES:
            domain = provider[0]
            if domain in suspended:
                continue
            tab = page.context.new_page()
            try:
                print(f"Ciclo {cycle}: tentando {domain}", flush=True)
                if domain == "tubetranscript.com":
                    response = tab.goto(provider[1], wait_until="domcontentloaded", timeout=25000)
                    checar_resposta(response, tab, domain)
                    checar_pagina(tab)
                    field = find_visible_input(tab)
                    if field is None:
                        raise ValueError("Campo de URL ausente")
                    field.fill(video.url_do_formulario, timeout=12000)
                    if not click_transcript_button(tab):
                        raise ValueError("Botão de transcrição ausente")
                    raw = exportar(tab, monotonic() + TRANSCRIPT_WAIT_SECONDS, PlaywrightTimeout)
                else:
                    raw = baixar_alternativo(tab, video, provider, TRANSCRIPT_WAIT_SECONDS, PlaywrightTimeout)
                # Apenas exportações integrais. Alguns sites omitem os horários.
                clean = normalize_whitespace(raw)
                if count_timestamps(clean) < MIN_TIMESTAMP_COUNT:
                    clean = "TRANSCRIPT\n\n" + clean
                transcript = prepare_transcript(clean)
                if not transcript:
                    raise ValueError("Exportação não passou na validação de lives")
                return transcript, domain
            except RestricaoDoServico as exc:
                suspended.add(domain)
                print(f"{domain}: suspenso nesta execução: {exc}")
            except Exception as exc:
                if "ERR_NAME_NOT_RESOLVED" in str(exc):
                    suspended.add(domain)
                mensagem = str(exc).partition("\n")[0][:250]
                print(f"{domain}: falha: {mensagem}")
            finally:
                tab.close()
        if len(suspended) == len(PROVEDORES):
            break
        if cycle < MAX_PROVIDER_CYCLES:
            time.sleep(WAIT_BETWEEN_CYCLES)
    return None, None


# =============================================================================
# PERSISTÊNCIA ATÔMICA
# =============================================================================

def save_transcript(info, transcript, source, fetched_at=None):
    video_id = info["id"]
    youtube_url = yt.url_video(video_id)
    if not validate_transcript(transcript):
        raise RuntimeError("Transcrição falhou na validação final.")

    fetched_at = fetched_at or datetime.now(yt.FUSO).isoformat(timespec="seconds")
    dia = yt.data_publicacao(info)

    output = (
        f"VIDEO_ID: {video_id}\n"
        f"URL: {youtube_url}\n"
        f"FETCHED_AT: {fetched_at}\n"
        f"SOURCE: {source}\n"
        f"PUBLISHED_DATE: {dia or 'unknown'}\n"
        f"TRANSCRIPT_LENGTH: {len(transcript)}\n\n"
        f"{transcript}\n"
    )

    temp_file = OUTPUT_FILE.with_name(
        f"{OUTPUT_FILE.stem}_novo{OUTPUT_FILE.suffix}"
    )
    temp_file.write_text(output, encoding="utf-8")

    saved = temp_file.read_text(encoding="utf-8", errors="ignore")
    transcript_part = saved.split("\n\n", 1)[1] if "\n\n" in saved else ""

    if not validate_transcript(transcript_part):
        temp_file.unlink(missing_ok=True)
        raise RuntimeError("Arquivo temporário não contém transcrição válida.")

    # Só substitui o arquivo anterior depois de toda a validação passar.
    temp_file.replace(OUTPUT_FILE)

    print("")
    print("=" * 72)
    print("TRANSCRIÇÃO SALVA COM SUCESSO")
    print("=" * 72)
    print(f"CHANNEL_NAME: {CHANNEL_NAME}")
    print(f"OUTPUT_FILE: {OUTPUT_FILE}")
    print(f"VIDEO_ID: {video_id}")
    print(f"URL: {youtube_url}")
    print(f"SOURCE: {source}")
    print(f"FETCHED_AT: {fetched_at}")
    print(f"TRANSCRIPT_LENGTH: {len(transcript)}")
    print(f"TIMESTAMPS: {count_timestamps(transcript)}")


# =============================================================================
# MAIN
# =============================================================================

def processar(page, info):
    video_id = info["id"]
    campos, anterior = arquivo_atual()
    mesmo = campos.get("VIDEO_ID") == video_id and validate_transcript(anterior)
    dia = yt.data_publicacao(info)
    try:
        salvo = date.fromisoformat(campos.get("PUBLISHED_DATE", ""))
    except ValueError:
        salvo = None

    if dia and salvo and dia < salvo and not mesmo:
        raise RuntimeError(f"A publicação de {dia} é mais antiga que a salva ({salvo}).")
    if mesmo and not FORCE_RETRANSCRIBE:
        print("Mesmo vídeo com transcrição válida. Reaproveitando o arquivo.")
        return "já disponível, sem nova coleta"

    transcript, source = try_all_providers(page, info)
    if not transcript and WHISPER_LOCAL:
        if mesmo:
            return "transcrição válida já salva para este vídeo, sem repetir o processamento"
        print("Legendas e sites esgotados. Tentando Whisper local uma vez.", flush=True)
        transcript = whisper_local.transcrever(info)
        source = whisper_local.FONTE
    if not validate_transcript(transcript):
        raise RuntimeError(
            f"Nenhuma transcrição válida para {CHANNEL_NAME} ({video_id}). "
            f"Arquivo anterior preservado: {OUTPUT_FILE}."
        )

    if mesmo:
        if campos.get("SOURCE") in dict(FONTES_DIRETAS) and source not in dict(FONTES_DIRETAS):
            return "legenda direta anterior mantida"
        if anterior == transcript:
            if dia and not salvo:
                save_transcript(info, anterior, campos.get("SOURCE", source), campos.get("FETCHED_AT"))
                return "texto idêntico, data de publicação acrescentada"
            print("Transcrição idêntica. Mantendo o horário da coleta original.")
            return "texto idêntico, sem alterações"
        if salvo and not dia:
            info = {**info, "upload_date": salvo.isoformat()}

    save_transcript(info, transcript, source)
    return f"transcrição salva por {source}"


def main():
    if CONTENT_KIND not in {"live", "video"}:
        raise ValueError("CONTENT_KIND deve ser 'live' ou 'video'.")

    if TRANSCRIPT_WAIT_SECONDS < 120:
        raise ValueError(
            "TRANSCRIPT_WAIT_SECONDS deve ser >= 120 segundos nesta versão."
        )

    print("")
    print("#" * 72)
    print(f"CANAL: {CHANNEL_NAME}")
    print(f"TIPO: {CONTENT_KIND}")
    print(f"ARQUIVO: {OUTPUT_FILE}")
    print(f"ESPERA POR PROVEDOR: {TRANSCRIPT_WAIT_SECONDS}s")
    print(f"CICLOS MÁXIMOS: {MAX_PROVIDER_CYCLES}")
    print("#" * 72)

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            viewport={"width": 1365, "height": 900},
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/140.0.0.0 Safari/537.36"
            ),
            locale="pt-BR",
            accept_downloads=True,
        )
        page = context.new_page()

        try:
            info = None
            try:
                info = find_latest_content(page)
                resultado = processar(page, info)
            except Exception:
                resumo(info, "**falha** · sem atualização")
                raise
            print(f"{CHANNEL_NAME}: {resultado}")
            resumo(info, resultado)
        finally:
            browser.close()


if __name__ == "__main__":
    main()
