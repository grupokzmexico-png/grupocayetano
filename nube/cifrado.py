# -*- coding: utf-8 -*-
"""Cifrado de las cookies de sesión del SAT antes de guardarlas en Supabase."""
import base64
import hashlib
import json
import os

from cryptography.fernet import Fernet, InvalidToken


def _fernet():
    secreto = os.environ.get("APP_SECRET", "")
    if len(secreto) < 32:
        raise RuntimeError("Falta APP_SECRET (mínimo 32 caracteres) en las variables de entorno.")
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(secreto.encode()).digest()))


def cifrar(obj):
    return _fernet().encrypt(json.dumps(obj).encode()).decode()


def descifrar(texto):
    try:
        return json.loads(_fernet().decrypt(texto.encode()))
    except (InvalidToken, ValueError):
        return None
