"""Label newly fetched data without changing any original records."""
# Add a source note without rewriting any measurements in the fetched archive.


def annotate(folder):
    note = folder/'SOURCE.txt'
    if note.exists():
        return
    if folder.name.startswith('night1.'):
        source, script, study = 'Tests', 'Tests/night1.sh', '训练数据采集'
    elif folder.name.startswith('showcase.'):
        source, script, study = 'Tests/four', 'Tests/four.sh', '四调度器交接、标定与五方对照'
    else:
        raise ValueError(f'未知的批次来源 {folder.name}')
    with note.open('x', encoding='utf-8') as out:
        print(study, '测试目录  '+source, '入口  '+script, '批次  '+folder.name, sep='\n', file=out)
