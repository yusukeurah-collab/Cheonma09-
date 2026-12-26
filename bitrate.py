"""Calcule les débits pour atteindre une taille de fichier visée."""

# qualité : (taille visée en Mo, débit audio en kbit/s)
CIBLES = {"360p": (76, 96), "720p": (180, 128)}


def debits(qualite: str, duree_s: float) -> dict:
    """Retourne les débits en kbit/s pour une qualité et une durée en secondes."""
    taille, audio = CIBLES[qualite]
    video = int(taille * 8388.608 / duree_s) - audio
    if video <= 0:
        raise ValueError("Vidéo trop longue pour la taille visée")
    return {
        "video": video,
        "maxrate": int(video * 1.5),
        "bufsize": video * 2,
        "audio": audio,
    }


def args_ffmpeg(qualite: str, duree_s: float) -> list:
    d = debits(qualite, duree_s)
    return [
        "-b:v", f"{d['video']}k",
        "-maxrate", f"{d['maxrate']}k",
        "-bufsize", f"{d['bufsize']}k",
        "-b:a", f"{d['audio']}k",
    ]


if __name__ == "__main__":
    for q in CIBLES:
        print(q, " ".join(args_ffmpeg(q, 23 * 60 + 49)))
