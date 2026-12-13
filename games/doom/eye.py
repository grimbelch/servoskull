"""Keep the centre of the live 320x240 viewport and move stats inside the round bezel."""

from functools import lru_cache

from PIL import Image, ImageDraw, ImageFont

from .routes import ROUTES


@lru_cache(maxsize=4)
def _font(size):
    try:
        return ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSansCondensed-Bold.ttf", size)
    except OSError:
        return ImageFont.load_default(size=size)


def render(level, screen=None, player=None, message=""):
    image = (Image.fromarray(screen).crop((40, 0, 280, 240)) if screen is not None
             else Image.new("RGB", (240, 240), (15, 10, 9)))
    draw = ImageDraw.Draw(image)

    def label(x, y, text, size, color):
        draw.text((x, y), text, fill=color, anchor="mm", font=_font(size),
                  stroke_width=2, stroke_fill=(15, 8, 5))

    label(120, 18, f"E1M{level}", 15, "#ffda83")
    if player is not None:
        label(74, 204, f"+{int(player.health)}", 19, "#ff775e")
        label(166, 204, f"{int(player.armor)}%", 18, "#9be492")
    if message:
        draw.rectangle((0, 84, 239, 156), fill=(35, 17, 11))
        label(120, 106, ROUTES[level][0].upper(), 15, "#ffda83")
        label(120, 135, message.upper(), 19, "#ff775e")
    return image
