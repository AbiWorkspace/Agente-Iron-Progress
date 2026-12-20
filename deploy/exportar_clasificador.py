"""Exporta los pesos ajustados sin el generador aleatorio de entrenamiento de NumPy 2."""
import pickle
import sys

import joblib

modelo = joblib.load(sys.argv[1])
clasificador = modelo.named_steps["clf"]
del clasificador._rng
for arbol in clasificador.estimators_.flat:
    arbol.random_state = None
with open(sys.argv[2], "wb") as archivo:
    pickle.dump(modelo, archivo, protocol=4)
