#!/usr/bin/env python3
"""Refina os trechos de gráfico (sem rosto) do rosto.json com precisão de 0,1 s.
Uso: python3 scripts/graficos.py brutos/YT02.mp4  -> adiciona 'graficos': [[ini, fim], ...] em trabalho/YT02/rosto.json"""
import json, subprocess, sys
from pathlib import Path
import cv2, numpy as np
ROOT = Path(__file__).resolve().parent.parent
src = sys.argv[1]
rp = ROOT / "trabalho" / Path(src).stem / "rosto.json"
R = json.loads(rp.read_text())
w, h = 960, 540
det = cv2.FaceDetectorYN.create(str(ROOT / "trabalho/models/face_detection_yunet_2023mar.onnx"), "", (w, h), 0.6)
def tem_rosto(t):
    raw = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{t:.2f}", "-i", src, "-frames:v", "1", "-vf", f"scale={w}:{h}",
                          "-f", "rawvideo", "-pix_fmt", "bgr24", "-"], capture_output=True).stdout
    _, f = det.detect(np.frombuffer(raw, np.uint8).reshape(h, w, 3))
    return f is not None and len(f) > 0
def borda(a, b, alvo):  # primeiro t em [a,b] com tem_rosto == alvo (busca a cada 0,1 s)
    t = a
    while t <= b:
        if tem_rosto(t) == alvo:
            return round(t, 2)
        t += 0.1
    return round(b, 2)
gr = []
for iv in R["intervalos"]:
    if iv["estado"] == "sem_rosto" and iv["fim"] - iv["inicio"] >= 2 and iv["inicio"] > 0:
        ini = borda(iv["inicio"] - 1.0, iv["inicio"] + 0.5, False)
        fim = borda(iv["fim"] - 1.0, iv["fim"] + 1.0, True)
        gr.append([ini, fim])
        print(f"gráfico {ini:8.2f} - {fim:8.2f}")
R["graficos"] = gr
rp.write_text(json.dumps(R, indent=1))
