"""Empaquetar solo los archivos de ejecución de HEAD. No incluye historial Git ni .env."""
import fnmatch
from pathlib import Path
import subprocess
import sys


def git(*args):
    return subprocess.check_output(["git", *args], text=True)


def empaquetar(destino):
    # Las reglas de este proyecto son globs de un nivel bajo una raíz denegada.
    reglas = git("show", "HEAD:.dockerignore").splitlines()
    if reglas[0] != "**":
        raise ValueError("Se requiere una lista explícita de rutas permitidas")
    archivos = {"Dockerfile", ".dockerignore", "compose.yaml", ".env.example",
                "deploy/compose.aws.yaml", "deploy/Caddyfile"}
    for ruta in git("ls-tree", "-r", "--name-only", "HEAD").splitlines():
        for regla in reglas[1:]:
            patron = regla.removeprefix("!")
            if ruta.count("/") == patron.count("/") and fnmatch.fnmatchcase(ruta, patron):
                if regla.startswith("!"):
                    archivos.add(ruta)
                else:
                    archivos.discard(ruta)
    with Path(destino).open("xb") as salida:
        subprocess.run(["git", "archive", "--format=tar.gz", "HEAD", "--", *sorted(archivos)],
                       stdout=salida, check=True)


if __name__ == "__main__":
    empaquetar(sys.argv[1])
