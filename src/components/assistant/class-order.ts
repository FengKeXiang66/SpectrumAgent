import type {ExperimentScore} from './api';

// Match experiments/class_order.py, including numeric segments in sample names.
export function compareClasses(a:string,b:string) {
  const left=a.toLowerCase().split(/([0-9]+)/), right=b.toLowerCase().split(/([0-9]+)/);
  for(let i=0;i<Math.min(left.length,right.length);i++){
    let x=left[i], y=right[i];
    if(i%2){
      x=x.replace(/^0+/, ''); y=y.replace(/^0+/, '');
      if(x.length!==y.length)return x.length-y.length;
    }
    if(x!==y)return x<y?-1:1;
  }
  return left.length-right.length || (a===b?0:a<b?-1:1);
}

export function displayScore(score:ExperimentScore,classes:Record<string,string>){
  const ids=score.confusion_labels;
  const name=(i:number)=>classes[ids[i]]??String(ids[i]);
  const order=ids.map((_,i)=>i).sort((a,b)=>compareClasses(name(a),name(b)));
  return {...score,
    confusion_labels:order.map(i=>ids[i]),
    confusion:order.map(i=>order.map(j=>score.confusion[i][j])),
    confusion_unclassified:score.confusion_unclassified&&order.map(i=>score.confusion_unclassified![i]),
    per_class:[...score.per_class].sort((a,b)=>compareClasses(a.name,b.name)),
  };
}
