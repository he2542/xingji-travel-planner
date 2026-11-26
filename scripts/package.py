import tarfile
import sys
from pathlib import Path
root=Path(__file__).resolve().parents[1]
excluded={'.venv','node_modules','data','__pycache__','.pytest_cache','.git','test-results','playwright-report','outputs','dist'}
target=root/'outputs/source.tar.gz'
with tarfile.open(target,'w:gz') as tar:
    for file in root.rglob('*'):
        relative=file.relative_to(root)
        if not file.is_file() or any(p in excluded for p in relative.parts) or file.name in ('.env','tsconfig.tsbuildinfo'):
            continue
        tar.add(file,arcname=str(relative).replace('\\','/'))
    if '--release' in sys.argv:
        for base,destination in [(root/'outputs/wheels','backend/wheels'),(root/'frontend/dist','frontend/dist')]:
            for file in base.rglob('*'):
                if file.is_file():
                    tar.add(file,arcname=destination+'/'+str(file.relative_to(base)).replace('\\','/'))
print(f'已打包源码：{target}（不含密钥、运行数据与依赖目录）')
