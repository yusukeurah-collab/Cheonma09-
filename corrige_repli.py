"""Corrige le repli CloudConvert : libellé correct et qualités en parallèle.
A lancer à la racine du repo : python3 corrige_repli.py"""
from pathlib import Path

PIPE = Path("bot/jobs/fc_pipeline.py")
text = PIPE.read_text(encoding="utf-8")


def patch(old, new):
    global text
    if text.count(old) != 1:
        raise SystemExit("Rien modifié, repère introuvable :\n" + old[:200])
    text = text.replace(old, new)


if "_prov(" in text:
    raise SystemExit("Déjà appliqué.")

# 1. Libellé du fournisseur utilisé (FreeConvert ou CloudConvert).
patch('    last: dict[str, Any] = {"phase": "encode"}\n',
      '    last: dict[str, Any] = {"phase": "encode", "provider": "FreeConvert"}\n\n'
      '    def _prov(s: str) -> str:\n'
      '        return s.replace("FreeConvert", str(last.get("provider", "FreeConvert")), 1)\n')
patch('''    async def _on_process(pct: float, detail: str) -> None:
        await rt.repo.update_fields(job.id, progress=pct)
        await reporter.update(
            panels.stage_panel(
                title="FreeConvert", icon="☁️", filename=job.input_name,''',
'''    async def _on_process(pct: float, detail: str) -> None:
        await rt.repo.update_fields(job.id, progress=pct)
        await reporter.update(
            panels.stage_panel(
                title=_prov("FreeConvert"), icon="☁️", filename=job.input_name,''')
patch("settings_line=settings_line, job_id=job.id)",
      "settings_line=_prov(settings_line), job_id=job.id)")
patch("plan_summary=(_settings_line(job, res_h) if multi\n                          else settings_line),",
      "plan_summary=(_prov(_settings_line(job, res_h)) if multi\n                          else _prov(settings_line)),")

# 2. CloudConvert : qualités en parallèle, chacune avec la rotation des clés.
patch('''    async def _call_cc(cc_keys: str, cc_url: str) -> None:
        from bot.services import cloudconvert
        for res_h in resolutions:
            out = await _cancellable(
                cloudconvert.compress_remote_url(
                    cc_keys, cc_url, job.input_name, str(out_dir),
                    quality_profile=FC_PROFILE, resize=sizes[res_h],
                    process_cb=_on_process, download_cb=_on_download),
                token)
            await _deliver(res_h, Path(out))
''', '''    async def _call_cc(cc_keys: str, cc_url: str) -> None:
        from bot.services import cloudconvert
        last["provider"] = "CloudConvert"

        async def _one(res_h: int) -> None:
            out = await cloudconvert.compress_remote_url(
                cc_keys, cc_url, job.input_name, str(out_dir),
                quality_profile=FC_PROFILE, resize=sizes[res_h],
                process_cb=_on_process, download_cb=_on_download)
            await _deliver(res_h, Path(out))

        results = await _cancellable(
            asyncio.gather(*(_one(r) for r in resolutions), return_exceptions=True),
            token)
        for res_h, res in zip(resolutions, results):
            if isinstance(res, asyncio.CancelledError):
                raise res
            if isinstance(res, BaseException):
                skipped.append(f"{_res_label(res_h)}: CloudConvert — {res}")
        if not delivered:
            raise ValidationError("CloudConvert n'a livré aucune qualité : "
                                  + "; ".join(skipped))
''')

PIPE.write_text(text, encoding="utf-8")
compile(text, str(PIPE), "exec")
print("OK : fc_pipeline.py corrigé.")
