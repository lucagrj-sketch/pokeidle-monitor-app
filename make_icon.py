"""Gera o ícone do executável: gema rosa sobre fundo azul quadriculado."""
from PIL import Image, ImageDraw

TAM = 256
img = Image.new("RGB", (TAM, TAM), "#4256c9")
d = ImageDraw.Draw(img)
for y in range(0, TAM, 32):
    for x in range(0, TAM, 32):
        if (x // 32 + y // 32) % 2:
            d.rectangle([x, y, x + 31, y + 31], fill="#4b5fd9")
d.polygon([(128, 28), (212, 104), (128, 232), (44, 104)], fill="#ff5da2",
          outline="#2b1626", width=10)
d.polygon([(128, 28), (168, 104), (128, 232), (88, 104)], fill="#ff8fbc")
d.polygon([(128, 28), (212, 104), (44, 104)], fill="#ffb3d1")
img.save("icon.ico", sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
print("icon.ico gerado")
