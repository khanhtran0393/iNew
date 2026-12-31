"""Local broadcast artwork. Reserve the lower quarter for burned captions."""
import math
from PIL import Image, ImageDraw, ImageFont
from app.services.one_click_recovery import _font
from app.services.video_editor_service import FRAME_SIZES

def draw_card(job,index,path):
    width,height=FRAME_SIZES[job['aspect']]
    unit=min(width,height)
    base=Image.new('RGB',(width,height),'#081925')
    d=ImageDraw.Draw(base)
    for y in range(height):
        w=math.exp(-((y/height-.24)*3.6)**2)
        d.line((0,y,width,y),fill=(7+round(w*3),20+round(23*w),34+round(w*30)))
    x,y,r=int(width*.86),int(height*.235),int(unit*.42)
    for ratio in (.88,.94,1,1.35):
        k=int(r*ratio)
        d.ellipse((x-k,y-k,x+k,y+k),outline='#19445d',width=2)
    for angle in range(0,180,12):
        factor=math.sin(math.radians(angle))
        d.ellipse((x-int(r*factor),y-r,x+int(r*factor),y+r),outline='#1c4860',width=2)
        d.ellipse((x-r,y-int(r*factor),x+r,y+int(r*factor)),outline='#1c4860',width=2)
    accent='#60e2cd' if index%2==0 else '#ffc771'
    for angle in (125,161,207,247):
        px=x+r*math.cos(math.radians(angle))
        py=y+r*math.sin(math.radians(angle))
        d.ellipse((px-6,py-6,px+6,py+6),fill=accent)
    def font(size,bold=False):
        try:
            return ImageFont.truetype('arialbd.ttf' if bold else 'arial.ttf',size)
        except OSError:
            return _font(size,job['lines'][index])
    left=int(width*.075)
    right=width-left
    top=int(height*.075)
    d.text((left,top),'iNew',font=font(int(unit*.056),True),fill='#fff',anchor='lt')
    d.text((right,top+int(unit*.01)),'ĐIỂM TIN',font=font(int(unit*.028),True),fill=accent,anchor='rt')
    count=len(job['lines'])
    d.text((left,height*.245),f'{index+1:02d}   /   {count:02d}',font=font(int(unit*.036),True),fill=accent,anchor='ls')
    gap=max(3,int(unit*.008))
    step=(right-left+gap)/count
    for num in range(count):
        a=left+num*step
        d.rectangle((a,height*.27,a+step-gap,height*.274),fill=accent if num<=index else '#345568')
    title=job['lines'][index]
    for size in range(int(unit*.077),18,-2):
        typ=font(size,True)
        lines=['']
        for word in title.split():
            trial=(lines[-1]+' '+word).strip()
            if d.textlength(trial,font=typ)<width*.84:
                lines[-1]=trial
            else:
                lines.append(word)
        if len(lines)*size*1.26<height*.34 and all(d.textlength(v,font=typ)<width*.85 for v in lines):
            break
    for j,line in enumerate(lines):
        d.text((left,height*.324+j*size*1.26),line,font=typ,fill='#f4fafb',anchor='lt')
    source=job.get('sources',{}).get(str(job['ids'][index]),'')
    if source:
        d.text((left,height*.72),'Nguồn  /  '+source[:34],font=font(int(unit*.026)),fill='#a7c9d9',anchor='ls')
    base.save(path)

