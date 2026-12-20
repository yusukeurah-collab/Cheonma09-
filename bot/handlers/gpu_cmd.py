"""/gpu — shows whether FFmpeg can really use the Colab GPU (NVENC)."""
from __future__ import annotations

import os

from pyrogram import Client, enums, filters
from pyrogram.types import Message

from bot.handlers.cloud_compress import _allowed
from bot.services.gpu import _run, gpu_status


@Client.on_message(filters.command("gpu") & filters.private)
async def gpu_cmd(client: Client, message: Message) -> None:
    user_id = message.from_user.id if message.from_user else 0
    if not _allowed(user_id):
        await message.reply_text("⛔ Accès refusé.")
        return
    ffmpeg = os.environ.get("FFMPEG_PATH") or "ffmpeg"
    wait = await message.reply_text("🖥️ Test du GPU…")
    st = await gpu_status(ffmpeg, refresh=True)
    _, ver = await _run([ffmpeg, "-version"], timeout=10)
    ver = (ver.splitlines() or ["?"])[0].replace("ffmpeg version ", "")[:48]
    preset = os.environ.get("WATERMARK_PRESET") or "ultrafast"
    crf = os.environ.get("WATERMARK_CRF") or "24"

    lines = ["🖥️ <b>GPU et encodage</b>", ""]
    lines.append(f"🎮 GPU : {st.name} (driver {st.driver})" if st.name
                 else "🎮 GPU : aucun visible")
    if st.nvenc_ok:
        lines += ["⚡ NVENC : ✅ utilisable",
                  "➡️ <code>/watermark</code> et <code>/cloud_watermark</code> (repli local) encodent avec le GPU "
                  "(repli automatique sur le CPU en cas de souci)."]
    else:
        lines += [f"⚡ NVENC : ❌ {st.reason}",
                  f"➡️ Encodage sur le CPU : x264 {preset}, CRF {crf}."]
        if not st.name:
            lines.append("\nPour avoir un GPU : Colab → Exécution → Modifier le type "
                         "d'exécution → GPU, puis relance le launcher.")
        else:
            lines.append("\nRelance le launcher : il tente d'installer la bibliothèque "
                         "NVENC. En attendant, l'encodage reste sur le CPU "
                         "(x264 rapide).")
    lines += ["", f"🎞️ FFmpeg {ver}"]
    try:
        await wait.edit_text("\n".join(lines), parse_mode=enums.ParseMode.HTML)
    except Exception:  # noqa: BLE001
        await message.reply_text("\n".join(lines), parse_mode=enums.ParseMode.HTML)
