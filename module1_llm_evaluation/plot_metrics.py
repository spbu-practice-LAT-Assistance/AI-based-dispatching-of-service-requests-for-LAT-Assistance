"""Render standalone charts from the saved offline aggregate, without API calls."""
from pathlib import Path
import json
import math
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
import numpy as np

OUT=Path(__file__).resolve().parent
MODELS=('gigachat','stable','testing')
LABELS=('GigaChat 2','stable','testing')
COLORS=['#285e99','#16777b','#a55b26']


def main():
    data=json.loads((OUT/'metrics.json').read_text())
    main=data['main']; pairs=data['paired']; stages=data['stages']
    fig,axes=plt.subplots(2,2,figsize=(14,10),layout='constrained')
    x=np.arange(len(MODELS)); width=.24
    for i,(label,access) in enumerate((('Precision',lambda s:s['raw']['precision']['value']),('Recall',lambda s:s['raw']['recall']['value']),('F1',lambda s:s['raw']['f1']))):
        vals=[access(main[m]) for m in MODELS]
        bars=axes[0,0].bar(x+(i-1)*width,[100*v if v is not None else math.nan for v in vals],width,label=label,color=COLORS[i]); axes[0,0].bar_label(bars,fmt='%.1f',fontsize=8)
    axes[0,0].set_title('Извлечение объективных фактов (условные метрики)'); axes[0,0].set_ylim(0,115); axes[0,0].set_ylabel('%'); axes[0,0].legend(loc='upper left',ncols=3,fontsize=8)
    for i,(label,ref,obs) in enumerate((('Верный допуск','ready','ready'),('Ложный допуск','not_ready','ready'),('Верная остановка','not_ready','not_ready'),('Ложная остановка','ready','not_ready'))):
        axes[0,1].bar(x+(i-1.5)*.20,[stages[m]['operational_dispatch']['matrix'][ref][obs] for m in MODELS],.20,label=label,color=('#31825e','#b03a45','#66a1a1','#db995b')[i])
    axes[0,1].set_title('Операционные решения допуска'); axes[0,1].set_ylabel('Заявки'); axes[0,1].legend(fontsize=8,loc='upper left')
    for i,mode in enumerate(('raw_synthetic','masked')):
        vals=[pairs[m][mode]['raw']['f1'] for m in MODELS]; bars=axes[1,0].bar(x+(i-.5)*.30,[100*v if v is not None else math.nan for v in vals],.30,label=('До очистки','После очистки')[i],color=COLORS[i]); axes[1,0].bar_label(bars,fmt='%.1f',fontsize=9)
    axes[1,0].set_title('Парные F1 (общие завершённые пары)'); axes[1,0].set_ylim(0,115); axes[1,0].set_ylabel('%'); axes[1,0].legend(fontsize=9)
    for i,metric in enumerate(('mean','median','p95')):
        vals=[stages[m]['http_latency_ms'][metric] for m in MODELS]; bars=axes[1,1].bar(x+(i-1)*width,[v/1000 if v is not None else math.nan for v in vals],width,label=('Среднее','Медиана','P95')[i],color=COLORS[i]); axes[1,1].bar_label(bars,fmt='%.1f',fontsize=8)
    axes[1,1].set_title('Длительность HTTP 200 без rate limiter'); axes[1,1].set_ylabel('секунды'); axes[1,1].legend(fontsize=8)
    for ax in axes.flat:
        ax.set_xticks(x,LABELS); ax.grid(axis='y',alpha=.2); ax.set_axisbelow(True); ax.spines[['right','top']].set_visible(False)
    fig.suptitle('Модуль 1 · сравнение языковых моделей',fontsize=17,fontweight='bold')
    fig.savefig(OUT/'comparison.png',dpi=180); plt.close(fig)

    fields=list(main['gigachat']['raw']['by_field']); matrix=np.array([[main[m]['raw']['by_field'][field]['f1'] if main[m]['raw']['by_field'][field]['f1'] is not None else math.nan for m in MODELS] for field in fields])*100
    fig,ax=plt.subplots(figsize=(9,7),layout='constrained'); cmap=plt.get_cmap('YlGnBu').copy(); cmap.set_bad('#eeeeee'); im=ax.imshow(matrix,vmin=0,vmax=100,cmap=cmap,aspect='auto')
    ax.set_xticks(range(len(MODELS)),LABELS); ax.set_yticks(range(len(fields)),fields); ax.set_title('F1 по объективным полям (%)',fontweight='bold',pad=14)
    for i,row in enumerate(matrix):
        for j,value in enumerate(row): ax.text(j,i,'н/д' if math.isnan(value) else f'{value:.1f}',ha='center',va='center',color='white' if value>65 else '#15202b',fontsize=10)
    fig.colorbar(im,ax=ax,label='F1, %'); fig.savefig(OUT/'field_f1.png',dpi=180); plt.close(fig)

if __name__=='__main__': main()
