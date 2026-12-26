"""Vise une taille fixe sur CloudConvert (360p ~80 Mo, 720p ~180 Mo).
A lancer à la racine du repo : python3 cc_debit.py"""
from pathlib import Path

CC = Path("bot/services/cloudconvert.py")
text = CC.read_text(encoding="utf-8")

if "_apply_cc_bitrate" in text:
    raise SystemExit("Déjà appliqué.")


def patch(old, new, name):
    global text
    if text.count(old) != 1:
        raise SystemExit(f"Rien modifié ({name}) : repère introuvable ou non unique.")
    text = text.replace(old, new)


patch("from bot.services.freeconvert import (\n    QUALITY_PROFILES,\n",
      "from bot.services.freeconvert import (\n    QUALITY_PROFILES,\n"
      "    cbr_kbps_for,\n    target_duration as _target_duration,\n",
      "import")

patch("def _build_payload(*, video_url: str,",
'''def _apply_cc_bitrate(convert: dict, resize: Optional[tuple[int, int]]) -> None:
    """Remplace le CRF par un débit vidéo (kbit/s) qui vise la taille voulue.
    360p -> ~80 Mo avec audio 96k ; autres -> ~180 Mo avec audio 128k.
    Sans durée connue, le CRF est gardé."""
    dur = _target_duration.get()
    if dur <= 0:
        return
    height = resize[1] if resize else 0
    small = 0 < height <= 360
    mb = 80.0 if small else 180.0
    audio = 96 if small else 128
    kbps = cbr_kbps_for(mb, dur, audio)
    convert.pop("crf", None)
    convert["video_bitrate"] = kbps
    convert["audio_bitrate"] = audio
    log.info("CloudConvert : débit visé %d kbit/s pour ~%d Mo (durée %.0f s)",
             kbps, mb, dur)


def _build_payload(*, video_url: str,''', "helper")

patch('        convert["width"], convert["height"] = resize\n    return {\n',
      '        convert["width"], convert["height"] = resize\n'
      '    _apply_cc_bitrate(convert, resize)\n    return {\n',
      "appel")

compile(text, str(CC), "exec")
CC.write_text(text, encoding="utf-8")
print("OK : cloudconvert.py modifié pour viser la taille.")
