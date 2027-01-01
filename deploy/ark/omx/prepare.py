"""从实例原始配置生成独立覆盖，不修改共用模板或镜像。"""
from pathlib import Path
import sys
import xml.etree.ElementTree as ET


def prepare(original, template, output):
    xml = ET.parse(original, parser=ET.XMLParser(target=ET.TreeBuilder(insert_comments=True)))
    encoders = xml.find('Encoders')
    avc = xml.findall('./Encoders/MediaCodec[@type="video/avc"]')
    if len(avc) != 1 or avc[0].get('name') != 'OMX.google.h264.encoder':
        raise ValueError('原镜像 AVC 编码器清单不匹配，请重新核实镜像后重试')
    encoders.remove(avc[0])
    command = []
    for line in template.read_text(encoding='utf-8').partition('\n    command:\n')[2].splitlines():
        if not line.startswith('      - '):
            break
        command.append(line)
    if not command or not all('=' in line and not line.startswith('      - androidboot.use_redroid_omx=') for line in command):
        raise ValueError('安卓启动参数格式已变，请人工核对模板后重试')
    overlay = Path(__file__).with_name('compose.omx.yaml').read_text(encoding='utf-8').rstrip()
    (output / 'compose.omx.yaml').write_text('\n'.join([overlay, '    command:', *command, '      - androidboot.use_redroid_omx=1', '']), encoding='utf-8', newline='\n')
    xml.write(output / 'media_codecs_google_video.xml', encoding='utf-8', xml_declaration=True)


if __name__ == '__main__':
    prepare(*map(Path, sys.argv[1:]))
