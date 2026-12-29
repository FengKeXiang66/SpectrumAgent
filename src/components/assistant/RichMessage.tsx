import {createElement, type ReactNode} from 'react';
import {renderToString} from 'katex';

function formula(source:string, key:number) {
  const display = source.startsWith('$$') || source.startsWith('\\[');
  const width = source.startsWith('$') && !display ? 1 : 2;
  const tex = source.slice(width,-width).trim();
  if (!tex || tex.length > 4096) return source;
  try {
    // Native MathML keeps equations offline and works with the desktop style CSP.
    const math = renderToString(tex,{output:'mathml',displayMode:display,trust:false,
      throwOnError:true,strict:'error',maxExpand:250,maxSize:10});
    return <span key={key} className={display?'assistant-equation':'assistant-math'}
      dangerouslySetInnerHTML={{__html:math}}/>;
  } catch {
    return source;
  }
}

function inline(text:string) {
  return text.split(/(`[^`\n]+`|\$\$[\s\S]+?\$\$|\\\[[\s\S]+?\\\]|\\\(.+?\\\)|(?<![\\$])\$(?![\s$])[^$\n]+?(?<!\s)\$(?!\d)|\*\*[^*\n]+\*\*|\*[^*\n]+\*)/g).map((part,i)=>{
    if(i%2===0)return part;
    if(part.startsWith('`'))return <code key={i}>{part.slice(1,-1)}</code>;
    if(!part.startsWith('*'))return formula(part,i);
    return part.startsWith('**')?<strong key={i}>{part.slice(2,-2)}</strong>:<em key={i}>{part.slice(1,-1)}</em>;
  });
}

const cells=(line:string)=>line.trim().replace(/^\||\|$/g,'').split(/(?<!\\)\|/).map(c=>c.trim().replaceAll('\\|','|'));
const list=/^\s*([-*+]|\d+\.)\s+(.+)/;
const heading=/^(#{1,4})\s+(.+)/;
export default function RichMessage({text}:{text:string}) {
  const lines=text.split(/\r?\n/);
  const blocks:ReactNode[]=[];
  const table=(i:number)=>lines[i]?.includes('|') && lines[i+1]?.includes('|') &&
    cells(lines[i+1]).every(c=>/^:?-{3,}:?$/.test(c)) && cells(lines[i]).length===cells(lines[i+1]).length;
  for(let i=0;i<lines.length;){
    const key=i,line=lines[i++];
    if(!line.trim())continue;
    if(line.startsWith('```')){
      const start=i;
      while(i<lines.length&&!lines[i].startsWith('```'))i++;
      blocks.push(<pre key={key}><code>{lines.slice(start,i++).join('\n')}</code></pre>);
    }else if(table(key)){
      const header=cells(line),rows:string[][]=[];
      i++;
      while(i<lines.length&&lines[i].includes('|'))rows.push(cells(lines[i++]));
      blocks.push(<div className="assistant-md-table" key={key}><table>
        <thead><tr>{header.map((c,j)=><th key={j}>{inline(c)}</th>)}</tr></thead>
        <tbody>{rows.map((row,r)=><tr key={r}>{header.map((_,j)=><td key={j}>{inline(row[j]??'')}</td>)}</tr>)}</tbody>
      </table></div>);
    }else if(heading.test(line)){
      const [,level,title]=line.match(heading)!;
      blocks.push(createElement('h'+level.length,{key},inline(title)));
    }else if(list.test(line)){
      const ordered=/^\s*\d/.test(line),items=[];
      i--;
      while(i<lines.length&&list.test(lines[i])&&/^\s*\d/.test(lines[i])===ordered)
        items.push(<li key={i}>{inline(lines[i++].match(list)![2])}</li>);
      blocks.push(ordered?<ol key={key}>{items}</ol>:<ul key={key}>{items}</ul>);
    }else{
      while(i<lines.length&&lines[i].trim()&&!lines[i].startsWith('```')&&!heading.test(lines[i])&&!list.test(lines[i])&&!table(i))i++;
      blocks.push(<p key={key}>{inline(lines.slice(key,i).join('\n'))}</p>);
    }
  }
  return <div className="assistant-md">{blocks}</div>;
}
