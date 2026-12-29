import test from 'node:test';
import assert from 'node:assert/strict';
import {createServer} from 'vite';
import {createElement} from 'react';
import {renderToStaticMarkup} from 'react-dom/server';
const vite=await createServer({server:{middlewareMode:true,watch:null,hmr:false},appType:'custom'});
test.after(()=>vite.close());
const {default:Rich}=await vite.ssrLoadModule('/src/components/assistant/RichMessage.tsx');
test('local MathML renders SNV, inline and multiline formulas, preserving code and invalid input',()=>{
  const text=String.raw`$$\bar{x}=\frac{1}{m}\sum_{i=1}^{m}x_i$$
行内 $x_i$ 和 \(s^2\)
\[
\sqrt{\frac{1}{m-\text{ddof}}}
\]
$$\badCommand{<img>}$$`+'\n`$x$`\n```\n$$x$$\n```';
  const html=renderToStaticMarkup(createElement(Rich,{text}));
  assert.equal(html.match(/<math\b/g)?.length,4);
  for(const tag of ['<mfrac>', '<msqrt>', '<msub>', 'display="block"', '&lt;img&gt;', '<code>$x$</code>', '<code>$$x$$</code>']) assert.ok(html.includes(tag),html);
  const unsafe=renderToStaticMarkup(createElement(Rich,{text:String.raw`$$\href{https://example.org}{link}$$ $$\includegraphics{test}$$`}));
  assert.doesNotMatch(unsafe,/<a |<img|<script|href=/);
});
test('safe block and inline Markdown preserves literal HTML and scrollable tables',()=>{
  const text='# 标题\n#### 小标题\n**加粗** *斜体* `code`\n- A\n- B\n1. C\n|名称|结果|\n|:---|---:|\n|x|**10**|\n```html\n<script>x</script>\n```\n<img src=x>';
  const html=renderToStaticMarkup(createElement(Rich,{text}));
  for(const token of ['<h1>标题','<h4>小标题','<strong>加粗','<em>斜体','<code>code','<ul>','<ol>','assistant-md-table','<th>结果','<td><strong>10','<pre><code>&lt;script','&lt;img'])assert.ok(html.includes(token),html);
  assert.doesNotMatch(html,/<script|<img/);
});
