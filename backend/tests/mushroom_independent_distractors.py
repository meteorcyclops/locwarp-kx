"""Authored geometric map objects; no mushroom reference pixels/descriptors."""
import math
from PIL import ImageDraw
from tests.test_mushroom_dark_map import dark_map


def distractor_cases():
    for x, y in ((.16, .27), (.61, .55)):
        for kind in ('house', 'fountain', 'route_ring', 'kite', 'balloon', 'parcel', 'bench', 'flowerbed'):
            image = dark_map()
            draw = ImageDraw.Draw(image)
            left, top = round(x * image.width), round(y * image.height)
            w, h = round(.17 * image.width), round(.075 * image.height)
            box = (left, top, left+w, top+h)
            if kind == 'house':
                draw.rectangle((left+25, top+65, left+w-25, top+h), fill=(226,160,65))
                draw.polygon([(left,top+65),(left+w//2,top),(left+w,top+65)], fill=(210,64,24))
                draw.rectangle((left+w//2-13,top+100,left+w//2+13,top+h), fill=(72,50,28))
            elif kind == 'fountain':
                draw.ellipse(box, fill=(154,185,187))
                draw.ellipse((left+10,top+10,left+w-10,top+h-10), fill=(45,175,235))
                draw.ellipse((left+45,top+45,left+w-45,top+h-45), fill=(220,245,250))
            elif kind == 'route_ring':
                draw.ellipse(box, outline=(202,95,250), width=24)
                draw.line((left+w//2,top,left+w//2,top+h), fill=(250,212,110), width=18)
            elif kind == 'kite':
                draw.polygon([(left+w//2,top),(left+w,top+h//2),(left+w//2,top+h),(left,top+h//2)], fill=(245,170,28))
                draw.line((left,top+h//2,left+w,top+h//2), fill=(70,45,95), width=8)
            elif kind == 'balloon':
                draw.ellipse((left+15,top,left+w-15,top+h-38), fill=(211,51,200))
                draw.line((left+w//2,top+h-38,left+w//2,top+h), fill=(245,230,240), width=5)
            elif kind == 'parcel':
                draw.rectangle(box, fill=(185,107,57))
                draw.rectangle((left+25,top+25,left+w-25,top+h-25), outline=(239,194,72), width=20)
                draw.line((left,top,left+w,top+h), fill=(90,47,24), width=16)
            elif kind == 'bench':
                draw.rounded_rectangle((left,top,left+w,top+45),radius=12,fill=(56,120,227))
                draw.rectangle((left+20,top+55,left+w-20,top+90),fill=(56,120,227))
                for off in (35,w-45):draw.rectangle((left+off,top+90,left+off+10,top+h),fill=(45,54,65))
            else:
                for index in range(6):
                    cx=left+w//2+round(math.cos(index*math.pi/3)*w*.27)
                    cy=top+h//2+round(math.sin(index*math.pi/3)*h*.27)
                    draw.ellipse((cx-32,cy-25,cx+32,cy+25),fill=(210,165,243))
                draw.ellipse((left+w//2-20,top+h//2-20,left+w//2+20,top+h//2+20),fill=(240,211,58))
            yield f'{kind}/{x}/{y}', image
