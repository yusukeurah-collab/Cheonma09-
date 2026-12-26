"""Repli CloudConvert pour la compression. A lancer a la racine du repo :
python3 ajout_cloudconvert.py"""
from pathlib import Path

files = {}


def patch(path, old, new):
    text = files.get(path) or Path(path).read_text(encoding="utf-8")
    if text.count(old) != 1:
        raise SystemExit(f"Rien modifie : repere introuvable dans {path} :\n{old}")
    files[path] = text.replace(old, new)


FC = "bot/services/freeconvert.py"
CC = "bot/services/cloudconvert.py"
PIPE = "bot/jobs/fc_pipeline.py"
CMD = "bot/handlers/cloud_compress.py"

if "_compress_local_file_one" in Path(CC).read_text(encoding="utf-8"):
    raise SystemExit("Deja applique.")

# 1. Toutes les cles FreeConvert refusees : garder le code d'erreur.
patch(FC, '''        raise RuntimeError(
            f"Toutes les clés FreeConvert sont refusées ou sans crédit "
            f"({last.status}). Ajoute une clé ou attends la remise à zéro du quota.")''',
'''        raise FCHttpError(
            f"Toutes les clés FreeConvert sont refusées ou sans crédit "
            f"({last.status}). Ajoute une clé ou attends la remise à zéro du quota.",
            last.status)''')

# 2. Compression d'un fichier envoye au bot, avec rotation des cles CloudConvert.
patch(CC, "async def compress_with_fallback(", '''async def _compress_local_file_one(api_key: str, local_path: str, dest_dir: str, *,
                                   quality_profile: str = "balanced",
                                   resize=None, process_cb: ProgressCB = None,
                                   download_cb: ProgressCB = None) -> str:
    from bot.services.freeconvert import _upload_file

    cfg = QUALITY_PROFILES[normalize_quality_profile(quality_profile)]
    name = os.path.basename(local_path)
    input_format = os.path.splitext(name)[1].lstrip(".").lower() or "mp4"
    suffix = resolution_label(resize[1]) if resize else None
    output_name = build_final_name(name, override_quality=suffix, output_ext="mp4")

    payload = _build_payload(video_url="", input_format=input_format,
                             output_filename=output_name, crf=cfg.crf,
                             preset=cfg.speed, resize=resize)
    payload["tasks"]["import-video"] = {"operation": "import/upload"}
    job = await _post_job(api_key, payload)
    job_id = job.get("id", "?")
    try:
        form = None
        for _ in range(30):
            for task in job.get("tasks") or []:
                if task.get("name") == "import-video":
                    form = (task.get("result") or {}).get("form")
            if form:
                break
            await asyncio.sleep(2)
            job = await _job_status(api_key, job_id)
        if not form:
            raise RuntimeError("CloudConvert n'a pas renvoyé de formulaire d'upload.")
        await _upload_file(form["url"], form.get("parameters") or {}, local_path)
        job = await _wait_for_job(api_key, job_id, process_cb)
    except BaseException:
        await _delete_job(api_key, job_id)
        raise

    url = _export_url(job)
    if not url:
        raise RuntimeError("CloudConvert a terminé sans URL d'export.")
    return await _download_file(url, os.path.join(dest_dir, output_name), download_cb)


async def compress_local_file(api_keys: str, *args, **kwargs):
    return await cc_with_key_rotation(
        api_keys, lambda key: _compress_local_file_one(key, *args, **kwargs))


async def compress_with_fallback(''')

# 3. /ccompress sur une video envoyee au bot.
patch(CMD, "if not fc_keys and not (url and cc_keys):", "if not fc_keys and not cc_keys:")
patch(CMD, '''            path = await _fc_compress_file(
                fc_keys, src_path, work, profile=profile, resize=resize,
                process_cb=panel.cb("Compression cloud"),
                download_cb=panel.cb("Réception"),
            )
''', '''            try:
                if not fc_keys:
                    raise RuntimeError("Aucune clé FreeConvert.")
                path = await _fc_compress_file(
                    fc_keys, src_path, work, profile=profile, resize=resize,
                    process_cb=panel.cb("Compression cloud"),
                    download_cb=panel.cb("Réception"),
                )
            except Exception as exc:  # noqa: BLE001
                if not cc_keys:
                    raise
                log.warning("FreeConvert failed (%s) — CloudConvert", exc)
                from bot.services import cloudconvert
                path = await cloudconvert.compress_local_file(
                    cc_keys, src_path, work, quality_profile=profile,
                    resize=resize, process_cb=panel.cb("Compression cloud"),
                    download_cb=panel.cb("Réception"),
                )
                provider = "cloudconvert"
''')

# 4. File d'attente, uniquement sans sous-titres.
patch(PIPE, '''    async def _call_fc(fc_video_url: str, fr_local: str) -> None:''',
'''    async def _call_cc(cc_keys: str, cc_url: str) -> None:
        from bot.services import cloudconvert
        for res_h in resolutions:
            out = await _cancellable(
                cloudconvert.compress_remote_url(
                    cc_keys, cc_url, job.input_name, str(out_dir),
                    quality_profile=FC_PROFILE, resize=sizes[res_h],
                    process_cb=_on_process, download_cb=_on_download),
                token)
            await _deliver(res_h, Path(out))

    async def _call_fc(fc_video_url: str, fr_local: str) -> None:
        try:
            await _run_fc(fc_video_url, fr_local)
        except freeconvert.FCHttpError as exc:
            cc_keys = os.environ.get("CLOUDCONVERT_API_KEYS", "")
            if (with_subs or delivered or not cc_keys
                    or exc.status not in freeconvert.KEY_REFUSED_STATUSES):
                raise
            log.warning("Job %s: FreeConvert unavailable (%s) — CloudConvert",
                        job.id, exc)
            await _call_cc(cc_keys, fc_video_url or video_url)

    async def _run_fc(fc_video_url: str, fr_local: str) -> None:''')

for path, text in files.items():
    compile(text, path, "exec")
for path, text in files.items():
    Path(path).write_text(text, encoding="utf-8")
print("OK : 4 fichiers modifies.")
