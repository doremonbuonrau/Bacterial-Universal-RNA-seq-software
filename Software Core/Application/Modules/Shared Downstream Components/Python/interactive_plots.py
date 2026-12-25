#!/usr/bin/env python3
"""Create offline interactive HTML plots for the bacterial downstream suite."""
from __future__ import annotations

import base64
import hashlib
import gzip
import html
import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

from finalize_results import read_result_sheet, read_table as read_result_table
from comparison_execution import parallel_map, run_command, worker_count, read_comparison_manifest, resolve_comparison_config
from typing import Iterable
from collections import Counter, defaultdict, OrderedDict

import networkx as nx
import numpy as np
import pandas as pd
import plotly.offline as py_offline
import plotly.express as px
import plotly.graph_objects as go
from plotly.subplots import make_subplots

PCA_GROUP_PALETTE = ["#2f8f83", "#d1775b", "#5f83bd", "#c4962c", "#8267a8", "#4f9b62", "#bd5f83", "#6c7a72"]


def _config_path(path: str | Path) -> Path:
    """Resolve configurations compacted by earlier versions for saved replay."""
    candidate = Path(path)
    if not candidate.is_file() and candidate.suffix.lower() == ".json":
        compressed = candidate.with_suffix(".json.gz")
        if compressed.is_file():
            return compressed
    return candidate


def load_config(path: str) -> dict:
    candidate = _config_path(path)
    opener = gzip.open if candidate.suffix.lower() == ".gz" else open
    with opener(candidate, "rt", encoding="utf-8-sig") as handle:
        return json.load(handle)


def read_table(path: str, dtype=None) -> pd.DataFrame:
    path = Path(path)
    return read_result_table(path, sep="," if path.suffix.lower() == ".csv" else "\t", dtype=dtype)


def normalize_id_column(df: pd.DataFrame, preferred: str = "gene_id") -> pd.DataFrame:
    if preferred not in df.columns:
        df = df.rename(columns={df.columns[0]: preferred})
    df[preferred] = df[preferred].astype(str)
    return df


def _figure_has_visible_colorbar(fig: go.Figure) -> bool:
    """Return True when Plotly will render a numeric colour scale.

    Plotly places colour bars outside the Cartesian paper by default.  The
    embedded report clips everything to its iframe, so figures with the normal
    small right margin could render the plot correctly while cutting off the
    complete bar.  Detect both shared colour axes and trace-owned colour bars
    before the HTML is written so enough canvas is always reserved.
    """
    layout = fig.layout.to_plotly_json()
    for key, value in layout.items():
        if re.fullmatch(r"coloraxis\d*", str(key)) and isinstance(value, dict):
            if value.get("showscale", True) is not False:
                return True

    colour_trace_types = {
        "heatmap", "contour", "histogram2d", "histogram2dcontour",
        "surface", "mesh3d", "cone", "streamtube", "isosurface", "volume",
        "choropleth", "choroplethmap", "choroplethmapbox",
    }
    for trace in fig.data:
        payload = trace.to_plotly_json()
        marker = payload.get("marker") if isinstance(payload.get("marker"), dict) else {}
        if marker.get("showscale") is True:
            return True
        if payload.get("showscale") is True:
            return True
        if str(payload.get("type", "")).lower() in colour_trace_types and payload.get("showscale", True) is not False:
            return True
    return False


_GSEA_CURVE_CACHE = OrderedDict()


def _write_gsea_curve_assets(meta: dict, output_path: Path) -> dict:
    """Keep exact unselected curves outside Plotly's repeatedly copied layout."""
    if meta.get("bra_kind") not in {"gsea_multi", "gsea_profile"}:
        return meta
    catalogue = meta.get("bra_enrichment_term_catalog", [])
    cache_curves = len(catalogue) <= 8192
    if not any("running" in term for term in catalogue):
        return meta
    folder = output_path.parent / "gsea.assets"
    if folder.is_symlink() or not folder.resolve().is_relative_to(output_path.parent.resolve()):
        raise ValueError("GSEA curve assets must stay beside their HTML")
    folder.mkdir(exist_ok=True)
    terms = []
    for term in catalogue:
        row = dict(term)
        running = row.pop("running", None)
        if running is not None:
            if len(running) != len(meta.get("bra_gsea_ranks", [])):
                raise ValueError(f"GSEA curve/rank length mismatch for {row.get('id')}")
            numeric = np.asarray(running)
            if numeric.ndim != 1 or numeric.dtype.kind not in "fiu" or not np.isfinite(numeric).all():
                raise ValueError(f"Invalid native GSEA curve for {row.get('id')}")
            numerical_digest = hashlib.sha256(np.asarray(running, dtype="<f8").tobytes()).digest()
            row["running_sha256"] = numerical_digest.hex()
            row["running_length"] = len(running)
            fingerprint = (numerical_digest
                           if cache_curves and type(running) in (list, tuple) and all(type(value) is float for value in running) else None)
            cached = _GSEA_CURVE_CACHE.get(fingerprint) if fingerprint is not None else None
            if cached is not None:
                key, expected = cached
                asset = folder / f"{key}.js"
                if asset.exists():
                    if asset.is_symlink() or hashlib.sha256(asset.read_bytes()).digest() != expected:
                        raise ValueError("Existing GSEA curve asset failed content verification")
                    row["running_asset"] = urllib.parse.quote(f"{folder.name}/{asset.name}", safe="/")
                    terms.append(row)
                    continue
            values = json.dumps(running, separators=(",", ":"), allow_nan=False)
            key = hashlib.sha256(values.encode("utf-8")).hexdigest()
            asset = folder / f"{key}.js"
            content = f'window.BRA_gseaCurveLoaded("{key}",{values});\n'.encode("utf-8")
            if asset.exists():
                if asset.is_symlink() or asset.read_bytes() != content:
                    raise ValueError("Existing GSEA curve asset failed content verification")
            else:
                asset.write_bytes(content)
            if fingerprint is not None:
                _GSEA_CURVE_CACHE[fingerprint] = (key, hashlib.sha256(content).digest())
                if len(_GSEA_CURVE_CACHE) > 8192:
                    _GSEA_CURVE_CACHE.popitem(last=False)
            row["running_asset"] = urllib.parse.quote(f"{folder.name}/{asset.name}", safe="/")
        terms.append(row)
    return {**meta, "bra_enrichment_term_catalog": terms}


def write_plot(fig: go.Figure, output_path: Path, title: str | None = None) -> None:
    """Write a standalone Plotly HTML that also behaves cleanly when embedded.

    The main Visualization Studio owns the toolbar while a specialized plot is
    embedded.  The same HTML keeps its lightweight export controls when opened
    directly from the result folder.
    """
    output_path.parent.mkdir(parents=True, exist_ok=True)
    if title:
        fig.update_layout(title=title)
    existing_margin = fig.layout.margin.to_plotly_json() if fig.layout.margin is not None else {}
    merged_margin = {"l": 70, "r": 35, "t": 52, "b": 58, **existing_margin}
    figure_meta = {**(fig.layout.meta if isinstance(fig.layout.meta, dict) else {}), "bra_filename": output_path.name}
    integrated_legend_lane = str(figure_meta.get("bra_kind") or "") in {
        "enrichment_rich_factor", "enrichment_dot", "multi_contrast_enrichment",
    }
    if _figure_has_visible_colorbar(fig) and not integrated_legend_lane:
        # The colour bar, tick labels, and title all have to fit inside the
        # iframe.  Once the user drags the bar away from the right edge, the
        # browser-side handler releases this reserve and the graph widens.
        merged_margin["r"] = max(170, int(merged_margin.get("r", 35) or 35))
    fig.update_layout(
        template="plotly_white",
        paper_bgcolor="#ffffff",
        plot_bgcolor="#ffffff",
        font={"family": "Segoe UI, Arial, sans-serif", "size": 13},
        margin=merged_margin,
        hoverlabel={
            "namelength": -1,
            "bgcolor": "#ffffff",
            "bordercolor": "#789083",
            "font": {"color": "#173426", "family": "Segoe UI, Arial, sans-serif", "size": 13},
            "align": "left",
        },
        dragmode="pan",
    )
    # Keep the scientific axes visually explicit in every Cartesian result.
    # Schematic/network figures intentionally hide their axes and are left alone.
    for axis in fig.select_xaxes():
        if axis.visible is not False:
            current_standoff = axis.title.standoff if axis.title is not None else None
            axis.update(
                title_standoff=current_standoff if current_standoff is not None else 14,
                automargin=True,
                showgrid=False,
                showline=True,
                linecolor="#000000",
                linewidth=1.15,
                ticks="outside",
                tickcolor="#000000",
                mirror=False,
            )
    for axis in fig.select_yaxes():
        if axis.visible is not False:
            current_standoff = axis.title.standoff if axis.title is not None else None
            axis.update(
                title_standoff=current_standoff if current_standoff is not None else 12,
                automargin=True,
                showgrid=False,
                showline=True,
                linecolor="#000000",
                linewidth=1.15,
                ticks="outside",
                tickcolor="#000000",
                mirror=False,
            )
    plot_config = {
        "responsive": True,
        "displaylogo": False,
        "scrollZoom": True,
        "modeBarButtonsToRemove": ["toImage"],
        # Use Plotly's own edit layer for colour bars.  This works across SVG,
        # WebGL, Cartesian, and polar traces and avoids competing pointer
        # handlers that could collapse the plotting domains.
        "editable": True,
        "edits": {
            "annotationPosition": False,
            "annotationTail": False,
            "annotationText": False,
            "axisTitleText": False,
            "colorbarPosition": True,
            "colorbarTitleText": False,
            "legendPosition": True,
            "legendText": False,
            "shapePosition": False,
            "titleText": False,
        },
    }
    fig.layout.meta = _write_gsea_curve_assets(figure_meta, output_path)
    try:
        text = fig.to_html(
            include_plotlyjs="directory",
            full_html=True,
            config=plot_config,
        )
    finally:
        fig.layout.meta = figure_meta
    try:
        runtime = output_path.parent / "plotly.min.js"
        if not runtime.is_file():
            runtime.write_text(py_offline.get_plotlyjs(), encoding="utf-8")
        # In the combined report, every specialized plot must use the iframe's
        # actual viewport height.  A fixed standalone figure height used to be
        # clipped at the bottom, which hid the x-axis even though the axis was
        # present in the Plotly figure.  Keep the DAG responsive as well: its
        # former 1320-pixel minimum width pushed the colour bar outside the
        # visible iframe on ordinary laptop displays.
        embedded_min = ".bra-embedded .js-plotly-plot{width:100vw!important;height:100vh!important;min-height:0!important}"
        css = f"""<style>
html,body{{margin:0;padding:0;background:#fff}}
body{{overflow:auto}}
.plot-export-bar{{max-width:1100px;margin:10px auto 4px;display:flex;justify-content:flex-end;align-items:center;gap:7px;font:12px/1.25 \"Segoe UI\",Arial,sans-serif}}
.plot-export-bar select,.plot-export-bar button{{border:1px solid #cfd9d2;border-radius:8px;background:#fff;color:#1f2b24;padding:6px 8px;font:inherit}}.plot-export-bar button{{cursor:pointer}}.plot-export-note{{color:#557064;margin-right:auto}}
.js-plotly-plot .plotly .modebar{{left:8px!important;right:auto!important;top:8px!important}}
.js-plotly-plot g.colorbar{{cursor:grab}}
.bra-embedded.bra-central-comparison .updatemenu-container{{display:none!important}}
.js-plotly-plot.bra-colorbar-dragging g.colorbar{{cursor:grabbing}}
.js-plotly-plot .bra-cell-label-draggable{{cursor:move!important;touch-action:none}}
.js-plotly-plot .bra-selection-info-annotation text{{font-size:min(var(--bra-plot-font-size,12px),12px)!important}}
.js-plotly-plot .bra-single-gene-statistic text{{font-size:min(var(--bra-plot-font-size,12px),var(--bra-stat-font-size,12px))!important}}
.js-plotly-plot .bra-circos-track-label text{{font-size:10px!important;font-weight:400!important}}
.js-plotly-plot .bra-circos-term-label text{{font-size:var(--bra-circos-term-font-size,9px)!important;font-weight:400!important}}
.js-plotly-plot .bra-circos-key-label text{{font-size:var(--bra-circos-term-font-size,10px)!important;font-weight:400!important}}
.js-plotly-plot .bra-chord-label text{{font-size:min(var(--bra-plot-font-size,8px),8px)!important}}
.bra-embedded .plot-export-bar,.bra-embedded .js-plotly-plot .plotly .modebar{{display:none!important}}
.bra-embedded{{overflow:hidden;height:100vh}}
.bra-gsea-header{{display:flex;align-items:flex-start;justify-content:space-between;gap:12px;padding:10px 14px 4px;box-sizing:border-box;font:13px/1.35 "Segoe UI",Arial,sans-serif;min-width:0}}
.bra-gsea-header select{{max-width:100%;width:100%;font:inherit;padding:6px;border:1px solid #bbcfc1;border-radius:5px;background:#fff;color:#174a3a}}
.bra-gsea-selector{{flex:0 1 42%;min-width:0}}
.bra-gsea-description{{flex:1;min-width:0;text-align:right;overflow-wrap:anywhere}}
.bra-gsea-description sup{{font-size:11px;vertical-align:baseline}}
.bra-gsea-legend{{display:flex;flex-wrap:wrap;gap:5px 14px;width:100%;max-height:88px;overflow:auto;min-width:0}}
.bra-gsea-legend span,.bra-gsea-legend button{{flex:0 1 220px;min-width:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}}
.bra-gsea-legend button{{text-align:left;border:0;background:transparent;padding:2px;cursor:pointer;color:inherit;font:inherit}}
.bra-gsea-legend i{{display:inline-block;width:18px;height:3px;vertical-align:middle;margin-right:5px}}
.bra-gsea-workspace.bra-embedded .js-plotly-plot{{height:calc(100vh - var(--bra-gsea-header-height,0px))!important}}
@media(max-width:520px){{.bra-gsea-header{{flex-direction:column;gap:6px}}.bra-gsea-selector{{width:100%;flex:auto}}.bra-gsea-description{{text-align:left}}}}
{embedded_min}
</style>"""
        toolbar = """<div class="plot-export-bar"><span class="plot-export-note">Maximum-quality export · SVG is vector and can be enlarged without pixelation</span><select id="braExportFormat"><option value="png">PNG</option><option value="svg">SVG · vector</option><option value="pdf">PDF</option><option value="tiff">TIFF</option><option value="jpeg">JPEG</option><option value="webp">WebP</option></select><button type="button" id="braExportButton">Export</button></div>"""
        export_script = r"""<script>
(()=>{
const MAX_PIXELS=100000000,MAX_DIM=12000,graph=()=>document.querySelector('.plotly-graph-div');
const stem=__STEM__;
function safe(v){return String(v||'Bacterial RNA plot').replace(/[<>:"/\\|?*\x00-\x1F]+/g,'_').replace(/[. ]+$/g,'').slice(0,140)||'Bacterial RNA plot';}
function blobFromUri(uri,type){const comma=uri.indexOf(','),meta=uri.slice(5,comma),payload=uri.slice(comma+1);let bytes;if(/;base64/i.test(meta)){const raw=atob(payload);bytes=new Uint8Array(raw.length);for(let i=0;i<raw.length;i++)bytes[i]=raw.charCodeAt(i);}else bytes=new TextEncoder().encode(decodeURIComponent(payload));return new Blob([bytes],{type:type||meta.split(';')[0]||'application/octet-stream'});}
function save(blob,name){const url=URL.createObjectURL(blob),a=document.createElement('a');a.href=url;a.download=name;document.body.appendChild(a);a.click();a.remove();setTimeout(()=>URL.revokeObjectURL(url),30000);}
function byteJoin(parts){const total=parts.reduce((sum,part)=>sum+part.length,0),out=new Uint8Array(total);let offset=0;for(const part of parts){out.set(part,offset);offset+=part.length;}return out;}
function textBytes(value){return new TextEncoder().encode(String(value));}
async function pdfFromJpeg(uri,pixelWidth,pixelHeight,pageWidthMm=297,pageHeightMm=210){const jpeg=await awaitBlobBytes(blobFromUri(uri,'image/jpeg')),pageWidth=Math.max(72,Number(pageWidthMm)||297)*72/25.4,pageHeight=Math.max(72,Number(pageHeightMm)||210)*72/25.4,scale=Math.min(pageWidth/pixelWidth,pageHeight/pixelHeight),drawWidth=pixelWidth*scale,drawHeight=pixelHeight*scale,x=(pageWidth-drawWidth)/2,y=(pageHeight-drawHeight)/2,content=`q\n${drawWidth.toFixed(3)} 0 0 ${drawHeight.toFixed(3)} ${x.toFixed(3)} ${y.toFixed(3)} cm\n/Im0 Do\nQ\n`,objects=[textBytes('<< /Type /Catalog /Pages 2 0 R >>'),textBytes('<< /Type /Pages /Kids [3 0 R] /Count 1 >>'),textBytes(`<< /Type /Page /Parent 2 0 R /MediaBox [0 0 ${pageWidth.toFixed(3)} ${pageHeight.toFixed(3)}] /Resources << /XObject << /Im0 4 0 R >> >> /Contents 5 0 R >>`),byteJoin([textBytes(`<< /Type /XObject /Subtype /Image /Width ${pixelWidth} /Height ${pixelHeight} /ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /DCTDecode /Length ${jpeg.length} >>\nstream\n`),jpeg,textBytes('\nendstream')]),textBytes(`<< /Length ${textBytes(content).length} >>\nstream\n${content}endstream`)];const header=textBytes('%PDF-1.4\n'),parts=[header],offsets=[0];let cursor=header.length;objects.forEach((body,index)=>{offsets.push(cursor);const object=byteJoin([textBytes(`${index+1} 0 obj\n`),body,textBytes('\nendobj\n')]);parts.push(object);cursor+=object.length;});const xref=cursor,rows=offsets.slice(1).map(offset=>String(offset).padStart(10,'0')+' 00000 n \n').join(''),tail=textBytes(`xref\n0 ${objects.length+1}\n0000000000 65535 f \n${rows}trailer\n<< /Size ${objects.length+1} /Root 1 0 R >>\nstartxref\n${xref}\n%%EOF\n`);parts.push(tail);return new Blob(parts,{type:'application/pdf'});}
async function awaitBlobBytes(blob){return new Uint8Array(await blob.arrayBuffer());}
function maxSize(ratio){ratio=Math.max(.05,Math.min(20,ratio||1));let w=Math.sqrt(MAX_PIXELS*ratio),h=w/ratio,f=Math.min(1,MAX_DIM/Math.max(w,h));return {width:Math.floor(w*f),height:Math.floor(h*f)};}
function plan(w,h){const ratio=w/h;let bw=Math.min(1800,w),bh=Math.round(bw/ratio);if(bh>1600){bh=Math.min(1600,h);bw=Math.round(bh*ratio);}const scale=Math.max(1,Math.min(w/bw,h/bh));return {bw,bh,scale};}
async function image(uri){return await new Promise((resolve,reject)=>{const im=new Image();im.onload=()=>resolve(im);im.onerror=()=>reject(new Error('Could not decode export image.'));im.src=uri;});}
async function canvasBlob(uri,fmt){const im=await image(uri),c=document.createElement('canvas');c.width=im.naturalWidth;c.height=im.naturalHeight;const ctx=c.getContext('2d',{alpha:fmt!=='jpeg'});if(!ctx)throw new Error('Could not allocate export canvas. Use SVG.');if(fmt==='jpeg'){ctx.fillStyle='#fff';ctx.fillRect(0,0,c.width,c.height);}ctx.drawImage(im,0,0);return await new Promise((resolve,reject)=>c.toBlob(b=>b?resolve(b):reject(new Error(fmt+' export is not supported by this browser.')),fmt==='jpeg'?'image/jpeg':'image/webp',1));}
function tiffBlob(data,w,h){const bytes=w*h*3,n=13,ifd=8,ifdBytes=2+n*12+4;let cur=ifd+ifdBytes,bits=cur;cur+=6;if(cur%2)cur++;const xr=cur;cur+=8,yr=cur;cur+=8,pix=cur,buf=new ArrayBuffer(pix+bytes),v=new DataView(buf);v.setUint8(0,73);v.setUint8(1,73);v.setUint16(2,42,true);v.setUint32(4,ifd,true);v.setUint16(ifd,n,true);let p=ifd+2;const e=(tag,type,count,val)=>{v.setUint16(p,tag,true);v.setUint16(p+2,type,true);v.setUint32(p+4,count,true);if(type===3&&count===1){v.setUint16(p+8,val,true);v.setUint16(p+10,0,true);}else v.setUint32(p+8,val,true);p+=12;};e(256,4,1,w);e(257,4,1,h);e(258,3,3,bits);e(259,3,1,1);e(262,3,1,2);e(273,4,1,pix);e(277,3,1,3);e(278,4,1,h);e(279,4,1,bytes);e(282,5,1,xr);e(283,5,1,yr);e(284,3,1,1);e(296,3,1,2);v.setUint32(p,0,true);v.setUint16(bits,8,true);v.setUint16(bits+2,8,true);v.setUint16(bits+4,8,true);v.setUint32(xr,600,true);v.setUint32(xr+4,1,true);v.setUint32(yr,600,true);v.setUint32(yr+4,1,true);const src=data.data,dst=new Uint8Array(buf,pix,bytes);for(let i=0,j=0;i<src.length;i+=4){dst[j++]=src[i];dst[j++]=src[i+1];dst[j++]=src[i+2];}return new Blob([buf],{type:'image/tiff'});}
async function tiff(uri){const im=await image(uri),c=document.createElement('canvas');c.width=im.naturalWidth;c.height=im.naturalHeight;const ctx=c.getContext('2d',{alpha:false,willReadFrequently:true});if(!ctx)throw new Error('Could not allocate TIFF canvas. Use SVG.');ctx.fillStyle='#fff';ctx.fillRect(0,0,c.width,c.height);ctx.drawImage(im,0,0);return tiffBlob(ctx.getImageData(0,0,c.width,c.height),c.width,c.height);}
async function exportImage(g,options){const figure=window.BRA_gseaExportFigure?.(g);if(!figure)return Plotly.toImage(g,options);const copy=document.createElement('div');copy.style.cssText='position:fixed;left:-10000px;top:0';document.body.append(copy);try{await Plotly.newPlot(copy,figure.data,figure.layout,{staticPlot:true});return await Plotly.toImage(copy,options);}finally{Plotly.purge(copy);copy.remove();}}
async function run(options={}){const g=graph();const btn=document.getElementById('braExportButton'),fmt=document.getElementById('braExportFormat')?.value||'png';if(!g)return;const old=btn?.textContent||'Export';if(btn){btn.disabled=true;btn.textContent='Exporting…';}try{const nativeCanvas=['enrichment_circos','single_gene_expression'].includes(g.layout?.meta?.bra_kind);if(fmt==='svg'){const rect=g.getBoundingClientRect(),ratio=Math.max(.05,rect.width/Math.max(1,rect.height)),uri=await exportImage(g,{format:'svg',width:nativeCanvas?g._fullLayout.width:2400,height:nativeCanvas?g._fullLayout.height:Math.round(2400/ratio),scale:1});save(blobFromUri(uri,'image/svg+xml'),safe(stem)+'.svg');return;}const rect=g.getBoundingClientRect(),size=maxSize(rect.width/Math.max(1,rect.height)),rp=plan(size.width,size.height);if(nativeCanvas){const targetWidth=rp.bw*rp.scale,targetHeight=rp.bh*rp.scale;rp.bw=g._fullLayout.width;rp.bh=g._fullLayout.height;rp.scale=Math.min(targetWidth/rp.bw,targetHeight/rp.bh);}if(fmt==='pdf'){const uri=await exportImage(g,{format:'jpeg',width:rp.bw,height:rp.bh,scale:rp.scale});save(await pdfFromJpeg(uri,Math.round(rp.bw*rp.scale),Math.round(rp.bh*rp.scale),Number(options?.pageWidthMm)||297,Number(options?.pageHeightMm)||210),safe(stem)+'.pdf');return;}const uri=await exportImage(g,{format:'png',width:rp.bw,height:rp.bh,scale:rp.scale});let blob,ext=fmt;if(fmt==='png')blob=blobFromUri(uri,'image/png');else if(fmt==='jpeg'||fmt==='webp')blob=await canvasBlob(uri,fmt);else if(fmt==='tiff'){blob=await tiff(uri);ext='tif';}else throw new Error('Unsupported format');save(blob,safe(stem)+'.'+(fmt==='jpeg'?'jpg':ext));}catch(err){alert('Plot export failed: '+err.message);}finally{if(btn){btn.disabled=false;btn.textContent=old;}}}
window.BRA_exportCurrentPlot=run;
document.getElementById('braExportButton')?.addEventListener('click',run);
})();
</script>""".replace('__STEM__', json.dumps(output_path.stem))
        selection_script = r"""<script>
// BRA_SELECTION_RUNTIME_VERSION: 66
(()=>{
const graph=()=>document.querySelector('.plotly-graph-div');
if(window.parent&&window.parent!==window)document.body.classList.add('bra-embedded');
function selectionArray(custom){if(Array.isArray(custom))return custom;if(ArrayBuffer.isView(custom))return Array.from(custom);if(custom&&typeof custom==='object'&&custom[0]!==undefined){try{return Array.from(custom);}catch(_err){}}return null;}
function parseSelection(custom){
  const values=selectionArray(custom);if(!values||values[0]!=='BRA_SELECTION')return null;
  const genes=String(values[3]||'').split(/[\/;,|]+/).map(x=>x.trim()).filter(Boolean);
  return {type:'bra-specialized-selection',term_id:String(values[1]||''),label:String(values[2]||values[1]||'Selected item'),genes:[...new Set(genes)],context:values.slice(4)};
}
function send(payload){if(window.parent&&window.parent!==window)window.parent.postMessage(payload,'*');if(window.opener&&!window.opener.closed){window.opener.postMessage(payload,'*');try{window.opener.focus();}catch(_err){}}}
function figureSnapshot(g){if(!g?.data||!g?.layout)return '';try{return JSON.stringify({data:g.data,layout:g.layout},(key,value)=>String(key).startsWith('_')||typeof value==='function'?undefined:value,2);}catch(_err){return '';}}
function sendFigureSnapshot(g,requestId=0){const figure=figureSnapshot(g);if(figure)send({type:'bra-specialized-figure',figure,requestId:Number(requestId)||0});}
function queueFigureSnapshot(g){clearTimeout(g?.__braFigureSnapshotTimer);if(g)g.__braFigureSnapshotTimer=setTimeout(()=>send({type:'bra-specialized-figure-dirty'}),120);}
function pointGenes(custom){const values=selectionArray(custom);if(!values||values[0]!=='BRA_SELECTION')return [];return String(values[3]||'').split(/[\/;,|]+/).map(x=>x.trim()).filter(Boolean);}
function normalizedGenes(values){return [...new Set((Array.isArray(values)?values:[values]).map(value=>String(value||'').trim()).filter(Boolean))];}
function safeHtml(value){return String(value??'').replace(/[&<>"']/g,char=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[char]));}
function boldPopupFields(value){return String(value??'').replace(/(^|<br>)(?!<b>)([^:]*?):\s*/g,(_match,prefix,label)=>`${prefix}<b>${label}:</b> `);}
function popupField(label,value){return `<b>${safeHtml(label)}:</b> ${String(value??'')}`;}
function formatPopupFieldTemplates(g){(g?.data||[]).forEach((trace,index)=>{const template=trace?.hovertemplate,formatted=typeof template==='string'?boldPopupFields(template):Array.isArray(template)?template.map(value=>typeof value==='string'?boldPopupFields(value):value):template;if(formatted!==template)try{Plotly.restyle(g,{hovertemplate:Array.isArray(formatted)?[formatted]:formatted},[index]);}catch(_err){}});}
function wrappedHtml(value,width=38,maxLines=5){
  const text=String(value??'').replace(/\s+/g,' ').trim();if(!text)return '';
  const words=[];for(const token of text.split(' ')){if(token.length<=width)words.push(token);else for(let offset=0;offset<token.length;offset+=width)words.push(token.slice(offset,offset+width));}
  const lines=[];let line='';for(const word of words){const next=line?line+' '+word:word;if(!line||next.length<=width)line=next;else{lines.push(line);line=word;if(lines.length>=maxLines-1)break;}}if(line&&lines.length<maxLines)lines.push(line);
  const used=lines.join(' ');if(used.length<text.length&&lines.length)lines[lines.length-1]=lines[lines.length-1].replace(/[.…]*$/,'')+'…';return lines.map(safeHtml).join('<br>');
}
function compactTickHtml(value){const number=Number(value);if(!Number.isFinite(number))return wrappedHtml(value,24,3);const absolute=Math.abs(number);if(absolute!==0&&(absolute<.001||absolute>=10000)){const parts=number.toExponential(2).split('e'),exponent=Number(parts[1]);return `${Number(parts[0])}×10<sup>${exponent}</sup>`;}return safeHtml(Number(number.toPrecision(6)).toString());}
function selectionInfoEnabled(){return window.__braShowSelectionInfo!==false;}
function cancelSelectionHover(g){clearTimeout(g?.__braHoverTimer);if(g){g.__braHoverTimer=null;g.__braHoverRevision=Number(g.__braHoverRevision||0)+1;}try{Plotly.Fx.unhover(g);}catch(_err){}if(g?.layout?.meta?.bra_kind==='single_gene_expression')(g.querySelectorAll?.('.bra-statistic-connector')||[]).forEach(node=>node.remove());}
function scheduleSelectionHover(g,match,delay=60){cancelSelectionHover(g);const revision=g.__braHoverRevision;g.__braHoverTimer=setTimeout(()=>{if(revision!==g.__braHoverRevision||!g.__braHasSelection||!selectionInfoEnabled())return;try{Plotly.Fx.hover(g,[match]);}catch(_err){}},delay);}
function clearTransientInfo(g){
  cancelSelectionHover(g);
  try{Plotly.Fx.unhover(g);}catch(_err){}
  const originalAnnotations=Array.isArray(g?.layout?.annotations)?g.layout.annotations:[];
  const originalShapes=Array.isArray(g?.layout?.shapes)?g.layout.shapes:[];
  const annotations=originalAnnotations.filter(item=>!String(item?.name||'').startsWith('BRA_SELECTION_INFO'));
  const shapes=originalShapes.filter(item=>!String(item?.name||'').startsWith('BRA_SELECTION_INFO'));
  const removed=annotations.length!==originalAnnotations.length||shapes.length!==originalShapes.length;
  const restoreEmpty=g?.layout?.meta?.bra_kind==='single_gene_expression'&&!g.__braHasSelection&&g.__braSingleGeneEmptyAnnotation&&!annotations.some(item=>String(item?.name||'')==='BRA_SINGLE_GENE_EMPTY');
  if(restoreEmpty)annotations.push({...g.__braSingleGeneEmptyAnnotation});
  if(!removed&&!restoreEmpty)return Promise.resolve();
  try{return Promise.resolve(Plotly.relayout(g,{annotations,shapes})).catch(()=>{});}catch(_err){return Promise.resolve();}
}
function comparisonCaption(value){return String(value??'').replace(/\bversus\b/gi,'vs');}
async function initializeDEPresentation(g){
  const filename=String(g.layout?.meta?.bra_filename||'').replace(/ /g,'_'),update={};
  for(const axis of Object.keys(g.layout||{}).filter(key=>/^[xy]axis\d*$/.test(key))){
    const spec=g.layout[axis];if(spec.type==='log')Object.assign(update,{[axis+'.dtick']:1,[axis+'.exponentformat']:'power',[axis+'.showexponent']:'all',[axis+'.minexponent']:0});if(Array.isArray(spec.ticktext))update[axis+'.ticktext']=spec.ticktext.map(comparisonCaption);
    if(spec.title?.text)update[axis+'.title.text']=comparisonCaption(spec.title.text);
  }
  if(g.layout.title?.text)update['title.text']=comparisonCaption(g.layout.title.text);
  for(const [index,menu] of (g.layout.updatemenus||[]).entries())for(const [position,button] of (menu.buttons||[]).entries())update[`updatemenus[${index}].buttons[${position}].label`]=comparisonCaption(button.label);
  if(window.parent!==window&&/^(de_gene_rank|de_pvalue_histogram|fold_change_comparison)_interactive\.html$/.test(filename))document.body.classList.add('bra-central-comparison');
  if(filename==='source_of_variation_interactive.html'){
    const factors=[...new Set((g.data||[]).flatMap(trace=>Array.from(trace.x||[])))];
    if(factors.length===1){update.annotations=[...(g.layout.annotations||[]).filter(a=>a.name!=='BRA_FACTOR_NOTE'),{name:'BRA_FACTOR_NOTE',text:'One eligible metadata factor: '+safeHtml(factors[0])+'. This summarizes all its conditions.',xref:'paper',yref:'paper',x:0,y:1.03,xanchor:'left',yanchor:'bottom',showarrow:false,font:{size:12}}];update['margin.t']=85;}
  }
  if(filename==='de_upset_interactive.html'&&!g.__braUpSetLegend){
    g.__braUpSetLegend=true;
    await Plotly.addTraces(g,[{type:'scatter',x:[null],y:[null],mode:'markers',name:'Included comparison · larger dark circle',marker:{size:11,color:'#173426'},showlegend:true,hoverinfo:'skip',meta:{bra_role:'legend_only'}},{type:'scatter',x:[null],y:[null],mode:'markers',name:'Excluded comparison · smaller pale circle',marker:{size:8,color:'#dfe7e1'},showlegend:true,hoverinfo:'skip',meta:{bra_role:'legend_only'}},{type:'bar',x:[null],y:[null],name:'Bar height · genes in exclusive intersection',marker:{color:'#2f8f83'},showlegend:true,hoverinfo:'skip',meta:{bra_role:'legend_only'}}]);
    update.showlegend=true;update.legend={x:1,y:1,xanchor:'right',yanchor:'top',orientation:'v',bgcolor:'rgba(255,255,255,.92)',bordercolor:'#cbd8d0',borderwidth:1,font:{size:11}};
  }
  if(filename==='expression_trend_clusters_interactive.html'){
    const axes=Object.keys(g.layout||{}).filter(key=>/^yaxis\d*$/.test(key)),rows=Math.ceil(axes.length/2),gap=Math.min(.16,.65/Math.max(1,rows-1)),height=(1-gap*(rows-1))/rows;
    const annotations=(g.layout.annotations||[]).map(a=>({...a}));
    axes.forEach((axis,index)=>{const row=Math.floor(index/2),top=1-row*(height+gap),bottom=top-height;update[axis+'.domain']=[bottom,top];const xaxis='xaxis'+axis.replace('yaxis','');update[xaxis+'.title.text']=row===rows-1?'Ordered condition':'';if(annotations[index]){annotations[index].y=top;annotations[index].yshift=12;}});
    update.annotations=annotations;
  }
  return Plotly.relayout(g,update);
}
function statisticText(value){const number=Number(value);if(!Number.isFinite(number))return 'NA';const absolute=Math.abs(number);return (absolute!==0&&(absolute>=100000||absolute<.0001))?number.toExponential(4):Number(number.toPrecision(7)).toString();}
function plotlyLinearQuantile(sorted,probability){if(!sorted.length)return null;const position=Math.max(0,Math.min(sorted.length-1,probability*sorted.length-.5)),lower=Math.floor(position),upper=Math.ceil(position),fraction=position-lower;return (1-fraction)*sorted[lower]+fraction*sorted[upper];}
function boxStatistics(values){const sorted=(values||[]).map(Number).filter(Number.isFinite).sort((a,b)=>a-b);if(!sorted.length)return null;const quantile=probability=>plotlyLinearQuantile(sorted,probability),q1=quantile(.25),median=quantile(.5),q3=quantile(.75),iqr=q3-q1,lowerLimit=q1-1.5*iqr,upperLimit=q3+1.5*iqr,mean=sorted.reduce((sum,value)=>sum+value,0)/sorted.length,sampleSD=sorted.length>=2?Math.sqrt(sorted.reduce((sum,value)=>sum+(value-mean)**2,0)/(sorted.length-1)):null;return {max:sorted[sorted.length-1],upperFence:[...sorted].reverse().find(value=>value<=upperLimit)??sorted[sorted.length-1],q3,median,mean,sampleSD,q1,lowerFence:sorted.find(value=>value>=lowerLimit)??sorted[0],min:sorted[0]};}
function singleGeneStatisticTraceIndices(g){const indices=[];(g?.data||[]).forEach((trace,index)=>{if(String(traceMeta(trace).bra_role||'')==='single_gene_statistic')indices.push(index);});return indices;}
function removeSingleGeneStatisticTraces(g){const indices=singleGeneStatisticTraceIndices(g);if(!indices.length)return Promise.resolve();try{return Promise.resolve(Plotly.deleteTraces(g,indices));}catch(_err){return Promise.resolve();}}
function singleGeneStatisticGroups(conditions,values){const groups=new Map();(conditions||[]).forEach((condition,index)=>{const raw=values?.[index];if(raw===null||raw===undefined||raw==='')return;const value=Number(raw);if(!Number.isFinite(value))return;const label=String(condition??'');if(!groups.has(label))groups.set(label,[]);groups.get(label).push(value);});return [...groups].map(([condition,groupValues])=>({condition,summary:boxStatistics(groupValues)})).filter(item=>item.summary);}
function singleGenePanelPosition(groupIndex){return {x:(Number(groupIndex)||0)+.22};}
function singleGeneStatisticTraces(conditions,values){const summaries=singleGeneStatisticGroups(conditions,values),specs=[['max','Max'],['q3','Q3'],['median','Median'],['mean','Mean'],['q1','Q1'],['min','Min']];return specs.map(([field,label])=>({type:'scatter',mode:'markers',name:'',x:summaries.map((_item,groupIndex)=>singleGenePanelPosition(groupIndex).x),y:summaries.map(item=>item.summary[field]),xaxis:'x2',yaxis:'y',customdata:summaries.map(item=>item.condition),text:summaries.map(item=>field==='mean'&&Number.isFinite(item.summary.sampleSD)?`<b>Mean (± SD):</b> ${statisticText(item.summary.mean)} ± ${statisticText(item.summary.sampleSD)}`:`<b>${label}:</b> ${statisticText(item.summary[field])}`),marker:{size:1,color:'rgba(0,0,0,0)'},hovertemplate:'%{text}<extra></extra>',hoverinfo:'skip',showlegend:false,meta:{bra_role:'single_gene_statistic',bra_statistic:field,bra_conditions:summaries.map(item=>item.condition)}}));}
function singleGeneStatisticAxis(g,groupCount){const fallback=[-.5,Math.max(.5,Math.max(1,Number(groupCount)||1)-.5)],rendered=g?._fullLayout?.xaxis?.range,range=Array.isArray(rendered)&&rendered.length===2&&rendered.every(value=>Number.isFinite(Number(value)))?rendered.map(Number):fallback;return {overlaying:'x',anchor:'y',type:'linear',range,visible:false,fixedrange:true,showgrid:false,zeroline:false};}
function singleGeneStatisticRows(g){
  const traces=(g?.data||[]).filter(trace=>traceMeta(trace).bra_role==='single_gene_statistic');
  return (traces[0]?.meta?.bra_conditions||[]).map((condition,index)=>({condition,metrics:traces.map(trace=>{
    const text=String(trace.text?.[index]||''),parts=/^<b>(.*?)<\/b>\s*(.*)$/.exec(text);
    return {field:trace.meta.bra_statistic,label:(parts?.[1]||'').replace(/:$/,''),value:parts?.[2]||text};
  })}));
}
function showSingleGeneStatistics(g){
  if(g?.layout?.meta?.bra_kind!=='single_gene_expression')return;
  const size=g._fullLayout?._size,axis=g._fullLayout?.xaxis,yaxis=g._fullLayout?.yaxis;
  if(!size||!axis||!yaxis||g.__braCalloutsApplying)return;
  const prefix='BRA_SELECTION_INFO_SINGLE_STAT_',shapePrefix='BRA_SINGLE_GENE_CALLOUT_',annotations=(g.layout.annotations||[]).filter(a=>!String(a.name||'').startsWith(prefix)),shapes=(g.layout.shapes||[]).filter(s=>!String(s.name||'').startsWith(shapePrefix)),rows=singleGeneStatisticRows(g),traces=(g.data||[]).filter(t=>traceMeta(t).bra_role==='single_gene_statistic'),items=[];
  const compact=value=>String(value).replace(/[-+]?\d*\.?\d+(?:e[-+]?\d+)?/gi,value=>Number(Number(value).toPrecision(4)).toString());
  if(g.__braHasSelection&&selectionInfoEnabled())rows.forEach((group,index)=>{
    const centre=axis.l2p(index),step=rows.length>1?Math.abs(axis.l2p(1)-axis.l2p(0)):size.w,left=Math.max(3,centre-step/2),right=Math.min(size.w-3,centre+step/2),side=rows.length===1||index<rows.length/2?1:-1,sourceX=centre+side*step*.13,space=side<0?sourceX-left:right-sourceX,width=Math.max(48,Math.min(150,space-12)),near=sourceX+side*7,far=near+side*width;
    group.metrics.forEach((metric,i)=>{const y=yaxis.l2p(Number(traces[i].y[index]));if(Number.isFinite(y))items.push({...metric,index,y,height:rows.length<=2?(metric.field==='mean'?38:24):(metric.field==='mean'?50:32),sourceX,near,far,width,left:Math.min(near,far),right:Math.max(near,far)});});
  });
  const gap=4;
  for(const index of new Set(items.map(item=>item.index))){
    const group=items.filter(item=>item.index===index).sort((a,b)=>a.y-b.y),height=group.reduce((sum,item)=>sum+item.height,0),ratio=Math.min(1,Math.max(.1,(size.h-8-gap*Math.max(0,group.length-1))/height));
    let edge=4;for(const item of group){item.height*=ratio;item.font=Math.min(item.width<78?10:12,12*ratio);item.center=Math.max(Math.min(item.y,size.h-4-item.height/2),edge+item.height/2);edge=item.center+item.height/2+gap;}
    edge=size.h-4;for(const item of [...group].reverse()){item.center=Math.min(item.center,edge-item.height/2);edge=item.center-item.height/2-gap;}
    edge=4;for(const item of group){item.center=Math.max(item.center,edge+item.height/2);edge=item.center+item.height/2+gap;}
  }
  for(const item of items){
    const px=value=>value/size.w,py=value=>1-value/size.h,name=item.index+'_'+item.field,top=item.center-item.height/2,bottom=item.center+item.height/2,value=safeHtml(compact(item.value));
    const pair=rows.length<=2,text=pair?(item.field==='mean'?`<b>Mean ± SD</b><br>${value}`:`<b>${safeHtml(item.label)}:</b> ${value}`):(item.field==='mean'?`<b>Mean ± SD</b><br>${value.replace(' ± ','<br>')}`:`<b>${safeHtml(item.label)}:</b><br>${value}`);
    if(pair){const width=Math.min(item.width,Math.max(68,(item.field==='mean'?value.length:compact(item.value).length+item.label.length+2)*7+12)),side=item.far>item.near?1:-1;item.width=width;item.far=item.near+side*width;item.left=Math.min(item.near,item.far);item.right=Math.max(item.near,item.far);}
    const path=`M ${px(item.sourceX)},${py(Math.max(0,Math.min(size.h,item.y)))} L ${px(item.near)},${py(item.center-5)} V ${py(top)} H ${px(item.far)} V ${py(bottom)} H ${px(item.near)} V ${py(item.center+5)} Z`;
    shapes.push({name:shapePrefix+name,type:'path',xref:'paper',yref:'paper',path,fillcolor:'#fff',line:{color:'#789083',width:1},layer:'above'});
    const measure=g.__braStatTextMeasure||(g.__braStatTextMeasure=document.createElement('canvas').getContext('2d'));if(measure){measure.font='700 '+(item.font||12)+'px '+(g.layout.font?.family||'Arial');const longest=Math.max(1,...text.split('<br>').map(line=>measure.measureText(line.replace(/<[^>]*>/g,'')).width));item.font=Math.max(7,Math.min(item.font||12,(item.font||12)*(item.width-8)/longest));}
    annotations.push({name:prefix+name,xref:'paper',yref:'paper',x:px((item.near+item.far)/2),y:py(item.center),text,showarrow:false,captureevents:false,xanchor:'center',yanchor:'middle',align:'left',width:item.width-6,font:{size:item.font||12,color:'#203b35'}});
  }
  if(JSON.stringify([annotations,shapes])===JSON.stringify([g.layout.annotations||[],g.layout.shapes||[]]))return;
  g.__braCalloutsApplying=true;Promise.resolve(Plotly.relayout(g,{annotations,shapes})).finally(()=>{g.__braCalloutsApplying=false;scheduleSingleGeneStatistics(g);});
}
function setSingleGeneStatisticMode(g,enabled){
  if(g?.layout?.meta?.bra_kind!=='single_gene_expression')return;
  const boxes=[];(g.data||[]).forEach((trace,index)=>{if(trace.type==='box')boxes.push(index);});
  if(boxes.length)try{Plotly.restyle(g,{hoverinfo:enabled?'skip':'all'},boxes);}catch(_err){}
  showSingleGeneStatistics(g);
}
function scheduleSingleGeneStatistics(g){
  clearTimeout(g.__braHoverTimer);
  const revision=Number(g.__braSelectionRevision||0);
  g.__braHoverTimer=setTimeout(()=>{if(revision===Number(g.__braSelectionRevision||0))showSingleGeneStatistics(g);},100);
}
async function resetSingleGeneExpression(g){
  if(g?.layout?.meta?.bra_kind!=='single_gene_expression')return;
  cancelSelectionHover(g);
  await removeSingleGeneStatisticTraces(g);
  await Plotly.restyle(g,{x:[[]],y:[[]],customdata:[[]],name:'Selected gene'},[0]);
  await Plotly.relayout(g,{'title.text':'','xaxis.autorange':true,'yaxis.autorange':true});
  showSingleGeneStatistics(g);
}
function singleGeneExpression(g,gene){
  const meta=g?.layout?.meta||{},matrix=meta.bra_expression_by_gene;
  if(meta.bra_kind!=='single_gene_expression'||!matrix||!Object.prototype.hasOwnProperty.call(matrix,gene))return false;
  const originalAnnotations=Array.isArray(g.layout?.annotations)?g.layout.annotations:[],emptyAnnotation=originalAnnotations.find(item=>String(item?.name||'')==='BRA_SINGLE_GENE_EMPTY');if(emptyAnnotation&&!g.__braSingleGeneEmptyAnnotation)g.__braSingleGeneEmptyAnnotation={...emptyAnnotation};
  const allowed=g.__braExpressionConditions,indices=(meta.bra_samples||[]).map((_sample,index)=>index).filter(index=>!allowed||allowed.includes(meta.bra_conditions[index])),samples=indices.map(index=>meta.bra_samples[index]),conditions=indices.map(index=>meta.bra_conditions[index]),values=indices.map(index=>matrix[gene][index]),custom=samples.map((sample,index)=>['BRA_SELECTION',gene,gene,gene,sample,conditions[index]||'']),annotations=originalAnnotations.filter(item=>!String(item?.name||'').startsWith('BRA_SELECTION_INFO')&&String(item?.name||'')!=='BRA_SINGLE_GENE_EMPTY');
  g.__braHasSelection=true;g.__braSelectedGenes=[gene];
  const statisticGroups=singleGeneStatisticGroups(conditions,values);
  try{return removeSingleGeneStatisticTraces(g).then(()=>Plotly.restyle(g,{x:[conditions],y:[values],name:gene,customdata:[custom],width:0.26,quartilemethod:'linear',hoveron:'boxes',hovertemplate:null,hoverinfo:selectionInfoEnabled()?'skip':'all',yhoverformat:'.6f'},[0])).then(()=>Plotly.relayout(g,{'title.text':'Single-gene expression · '+gene,annotations,'xaxis.type':'category','xaxis.autorange':true,'yaxis.autorange':true,yaxis2:null})).then(()=>Plotly.relayout(g,{xaxis2:singleGeneStatisticAxis(g,statisticGroups.length)})).then(()=>Plotly.addTraces(g,singleGeneStatisticTraces(conditions,values))).then(()=>fitEmbedded(g)).then(()=>{setSingleGeneStatisticMode(g,selectionInfoEnabled());scheduleSingleGeneStatistics(g);});}catch(_err){return Promise.resolve();}
}
function selectedGeneHeatmap(g,genes){
  const meta=g?.layout?.meta||{},matrix=meta.bra_heatmap_by_gene;
  if(meta.bra_kind!=='top_variable_gene_heatmap'||!matrix)return false;
  const chosen=normalizedGenes(genes).filter(gene=>Object.prototype.hasOwnProperty.call(matrix,gene)).slice(0,250);if(!chosen.length)return false;
  rememberTopVariableHeatmap(g);
  const samples=Array.isArray(meta.bra_samples)?meta.bra_samples:[],z=chosen.map(gene=>matrix[gene]),custom=chosen.map(gene=>samples.map(sample=>['BRA_SELECTION',gene,gene,gene,sample]));
  const height=Math.max(440,Math.min(1500,13*chosen.length+180));
  const displayHeight=window.parent&&window.parent!==window?Math.max(300,window.innerHeight-2):height;
  g.__braTopVariableIsFocused=true;
  try{return Promise.resolve(Plotly.restyle(g,{z:[z],y:[chosen],customdata:[custom]},[0])).then(()=>Plotly.relayout(g,{'title.text':chosen.length===1?'Selected gene heatmap · '+chosen[0]:'Selected genes heatmap · '+chosen.length+' genes',height:displayHeight,'xaxis.visible':true,'xaxis.showticklabels':true,'xaxis.autorange':true,'yaxis.visible':true,'yaxis.autorange':true})).then(()=>safeResize(g)).catch(()=>{});}catch(_err){return Promise.resolve();}
}
function cloneNested(value){if(Array.isArray(value))return value.map(cloneNested);if(ArrayBuffer.isView(value))return Array.from(value,cloneNested);return value;}
function rememberTopVariableHeatmap(g){
  if(g?.layout?.meta?.bra_kind!=='top_variable_gene_heatmap'||g.__braTopVariableDefault||!g.data?.[0])return;
  const trace=g.data[0],meta=g.layout.meta||{};
  g.__braTopVariableDefault={z:cloneNested(trace.z||[]),y:cloneNested(trace.y||[]),customdata:cloneNested(trace.customdata||[]),title:String(meta.bra_default_title||g.layout?.title?.text||'Top variable genes'),height:Number(meta.bra_default_height||g.layout?.height||720)};
}
function restoreTopVariableHeatmap(g){
  if(g?.layout?.meta?.bra_kind!=='top_variable_gene_heatmap')return false;
  rememberTopVariableHeatmap(g);const saved=g.__braTopVariableDefault;if(!saved)return false;
  const displayHeight=window.parent&&window.parent!==window?Math.max(300,window.innerHeight-2):saved.height;
  g.__braTopVariableIsFocused=false;
  try{return Promise.resolve(Plotly.restyle(g,{z:[cloneNested(saved.z)],y:[cloneNested(saved.y)],customdata:[cloneNested(saved.customdata)]},[0])).then(()=>Plotly.relayout(g,{'title.text':saved.title,height:displayHeight,'xaxis.title.text':'Sample','xaxis.visible':true,'xaxis.showticklabels':true,'xaxis.autorange':true,'yaxis.title.text':'Gene','yaxis.visible':true,'yaxis.showticklabels':true,'yaxis.autorange':true})).then(()=>safeResize(g)).catch(()=>{});}catch(_err){return Promise.resolve();}
}
function bindTopVariableBlankRestore(g){
  if(g?.layout?.meta?.bra_kind!=='top_variable_gene_heatmap'||g.__braTopVariableBlankBound)return;
  g.__braTopVariableBlankBound=true;let press=null;
  g.addEventListener('pointerdown',event=>{if(event.button!==0||event.target?.closest?.('.modebar')||event.target?.closest?.('g.colorbar'))return;press={time:Date.now(),x:event.clientX,y:event.clientY,moved:false};},true);
  g.addEventListener('pointermove',event=>{if(press&&Math.hypot(event.clientX-press.x,event.clientY-press.y)>5)press.moved=true;},true);
  g.addEventListener('pointerup',()=>{const current=press;press=null;if(!current||current.moved)return;setTimeout(()=>{if(!g.__braTopVariableIsFocused||Number(g.__braLastDataClickAt||0)>=current.time)return;if(restoreTopVariableHeatmap(g))send({type:'bra-specialized-clear-selection'});},100);},true);
  if(typeof g.on==='function')g.on('plotly_deselect',()=>{if(g.__braTopVariableIsFocused&&restoreTopVariableHeatmap(g))send({type:'bra-specialized-clear-selection'});});
}
function eventHitsPlotDatumAt(event){
  const selector='.point,.slice,.choroplethlocation,.box,.violin,.hm,.heatmap,.barlayer .point,.trace.bars .point',stack=[];if(event?.target)stack.push(event.target);if(Number.isFinite(Number(event?.clientX))&&Number.isFinite(Number(event?.clientY))&&typeof document?.elementsFromPoint==='function'){try{stack.push(...document.elementsFromPoint(Number(event.clientX),Number(event.clientY)));}catch(_err){}}return stack.some(item=>Boolean(item?.matches?.(selector)||item?.closest?.(selector)));
}
function pointInsideSvgPath(path,clientX,clientY){
  if(!path||typeof path.isPointInFill!=='function'||typeof path.getScreenCTM!=='function')return false;const svg=path.ownerSVGElement;if(!svg||typeof svg.createSVGPoint!=='function')return false;
  try{const point=svg.createSVGPoint();point.x=clientX;point.y=clientY;const ctm=path.getScreenCTM();if(!ctm)return false;const local=point.matrixTransform(ctm.inverse());return Boolean(path.isPointInFill(local)||(typeof path.isPointInStroke==='function'&&path.isPointInStroke(local)));}catch(_err){return false;}
}
function eventHitsPolarDatumGeometry(g,event){
  if(g?.layout?.meta?.bra_kind!=='enrichment_circos'||!Number.isFinite(Number(event?.clientX))||!Number.isFinite(Number(event?.clientY)))return false;
  const nodes=[...(g.querySelectorAll?.('.polarlayer .barlayer .point path,.polarlayer .trace.bars .point path,.polarlayer .barlayer path')||[])];return nodes.some(path=>pointInsideSvgPath(path,Number(event.clientX),Number(event.clientY)));
}
function eventHitsPlotDatum(g,event){return eventHitsPlotDatumAt(event)||eventHitsPolarDatumGeometry(g,event);}
function polarHoverDatumActive(g){return Boolean(g?.__braPolarHoverDatum||(Array.isArray(g?._hoverdata)&&g._hoverdata.some(item=>String(g?.data?.[Number(item?.curveNumber)]?.type||'').toLowerCase()==='barpolar')));}
function singleGeneDatumAt(g,event){
  if(g?.layout?.meta?.bra_kind!=='single_gene_expression')return false;
  return [...(g.querySelectorAll?.('.boxlayer .box,.boxlayer .point')||[])].some(node=>{const box=node.getBoundingClientRect();return event.clientX>=box.left-3&&event.clientX<=box.right+3&&event.clientY>=box.top-3&&event.clientY<=box.bottom+3;});
}
function bindBlankSelectionRestore(g){
  // Single-gene statistic cards are explicitly persistent: blank plot clicks
  // must not dismiss them. They change only with the selected gene or the
  // information-panel toggle.
  if(!g||g.__braBlankSelectionBound||g?.layout?.meta?.bra_kind==='single_gene_expression')return;g.__braBlankSelectionBound=true;let press=null;
  const restore=()=>{if(!g.__braHasSelection&&!g.__braTopVariableIsFocused)return;queueSelectionClear(g,{restoreTopVariable:true});send({type:'bra-specialized-clear-selection'});};
  g.addEventListener('pointerdown',event=>{if(event.button!==0||event.target?.closest?.('.modebar')||event.target?.closest?.('g.colorbar')||event.target?.closest?.('.infolayer .annotation'))return;const time=Date.now();if(eventHitsPlotDatum(g,event)||singleGeneDatumAt(g,event)){g.__braLastDataClickAt=time;press=null;return;}press={time,x:event.clientX,y:event.clientY,moved:false};},true);
  // Plotly places a drag-cover over the document on pointerdown. The release
  // then lands outside g; listen on window so blank clicks and drags finish.
  window.addEventListener('pointermove',event=>{if(press&&Math.hypot(event.clientX-press.x,event.clientY-press.y)>5)press.moved=true;},true);
  window.addEventListener('pointerup',event=>{const current=press;press=null;if(!current||current.moved||eventHitsPlotDatum(g,event))return;setTimeout(()=>{if(Number(g.__braLastDataClickAt||0)>=current.time)return;restore();},450);},true);
  window.addEventListener('pointercancel',()=>{press=null;},true);
  if(typeof g.on==='function')g.on('plotly_deselect',()=>{const now=Date.now();if(now<Number(g.__braSuppressDeselectUntil||0)||now-Number(g.__braLastDataClickAt||0)<550)return;restore();});
}
function suppressDeselect(g,delay=1200){if(g)g.__braSuppressDeselectUntil=Math.max(Number(g.__braSuppressDeselectUntil||0),Date.now()+delay);}
function isSelectionOverlay(trace){return ['BRA_RANK_SELECTION_OVERLAY','BRA_SELECTION_OVERLAY'].includes(String(trace?.meta||''));}
async function clearRankSelection(g){
  g.__braRankRevision=Number(g.__braRankRevision||0)+1;
  const annotations=(Array.isArray(g?.layout?.annotations)?g.layout.annotations:[]).filter(item=>String(item?.name||'')!=='BRA_RANK_SELECTION'&&!String(item?.name||'').startsWith('BRA_SELECTION_INFO'));
  const shapes=(Array.isArray(g.layout?.shapes)?g.layout.shapes:[]).filter(item=>!['BRA_RANK_SELECTION','BRA_SELECTION_INFO_POINTER'].includes(String(item?.name||'')));
  const indices=[];(g.data||[]).forEach((trace,index)=>{if(isSelectionOverlay(trace))indices.push(index);});g.__braPrimarySelection=null;
  if(indices.length)try{await Promise.resolve(Plotly.deleteTraces(g,indices));}catch(_err){}
  try{await Promise.resolve(Plotly.relayout(g,{annotations,shapes}));}catch(_err){}
}
async function clearSelectionVisuals(g,{preserveRevision=false,replaceChord=false}={}){
  if(String(g?.layout?.meta?.bra_kind||'').startsWith('gsea_'))return focusGsea(g);
  if(!g)return Promise.resolve();if(!preserveRevision)g.__braSelectionRevision=Number(g.__braSelectionRevision||0)+1;
  g.__braRegionSelection=null;cancelSelectionHover(g);suppressDeselect(g);const jobs=[],kind=String(g?.layout?.meta?.bra_kind||''),circos=kind==='enrichment_circos',chord=kind==='enrichment_gene_term_chord',selectable=selectionTraceIndices(g);if(circos)jobs.push(restoreCircosSelectionVisual(g));else if(chord){if(!replaceChord)jobs.push(restoreChordSelectionVisual(g));}else{for(const index of selectable)try{jobs.push(Promise.resolve(Plotly.restyle(g,{selectedpoints:null},[index])));}catch(_err){}}
  if(g.__braPiePullState){for(const [index,pull] of Object.entries(g.__braPiePullState)){try{jobs.push(Promise.resolve(Plotly.restyle(g,{pull:[pull]},[Number(index)])));}catch(_err){}}g.__braPiePullState=null;}
  jobs.push(restoreBarTickHighlight(g));g.__braSelectedTraceIndices=new Set();g.__braHasSelection=false;g.__braSelectedGenes=[];await Promise.allSettled(jobs);await clearRankSelection(g);await clearTransientInfo(g);
}
function queueSelectionClear(g,{restoreTopVariable=false}={}){
  if(!g)return Promise.resolve();const revision=Number(g.__braSelectionRevision||0)+1;g.__braSelectionRevision=revision;g.__braHasSelection=false;g.__braSelectedGenes=[];cancelSelectionHover(g);
  const work=async()=>{await clearSelectionVisuals(g,{preserveRevision:true});await resetSingleGeneExpression(g);if(restoreTopVariable){const restored=restoreTopVariableHeatmap(g);if(restored)await Promise.resolve(restored);}};
  g.__braSelectionWork=Promise.resolve(g.__braSelectionWork).catch(()=>{}).then(work);return g.__braSelectionWork;
}
function barAxisKey(trace){
  const horizontal=String(trace?.orientation||'v')==='h',prefix=horizontal?'y':'x',reference=String(horizontal?(trace?.yaxis||'y'):(trace?.xaxis||'x'));
  return reference===prefix?prefix+'axis':prefix+'axis'+reference.slice(1);
}
function restoreBarTickHighlight(g){
  const state=g?.__braBarTickState;if(!state)return Promise.resolve();const update={};
  for(const [axisKey,saved] of Object.entries(state)){update[axisKey+'.tickmode']=saved.tickmode??'auto';update[axisKey+'.tickvals']=saved.tickvals??null;update[axisKey+'.ticktext']=saved.ticktext??null;}
  g.__braBarTickState=null;try{return Promise.resolve(Plotly.relayout(g,update)).catch(()=>{});}catch(_err){return Promise.resolve();}
}
function emphasizeBarCategory(g,traceIndex,pointNumber){
  const trace=g?.data?.[traceIndex],computed=g?._fullData?.[traceIndex]||trace;if(String(trace?.type||computed?.type||'')!=='bar'||!Number.isInteger(Number(pointNumber)))return false;
  const horizontal=String(trace?.orientation||computed?.orientation||'v')==='h',category=(horizontal?computed?.y:computed?.x)?.[Number(pointNumber)];if(category===undefined||category===null)return false;
  const axisKey=barAxisKey(trace),fullAxis=g?._fullLayout?.[axisKey];if(String(fullAxis?.type||'').toLowerCase()!=='category')return false;
  const axis=g.layout?.[axisKey]||{},state=g.__braBarTickState||(g.__braBarTickState={});
  if(!state[axisKey])state[axisKey]={tickmode:axis.tickmode,tickvals:Array.isArray(axis.tickvals)?[...axis.tickvals]:null,ticktext:Array.isArray(axis.ticktext)?[...axis.ticktext]:null};
  const saved=state[axisKey],categories=[];
  (g.data||[]).forEach((candidate,index)=>{const decoded=g?._fullData?.[index]||candidate;if(String(candidate?.type||decoded?.type||'')!=='bar'||candidate.visible===false||barAxisKey(candidate)!==axisKey||((String(candidate.orientation||decoded?.orientation||'v')==='h')!==horizontal))return;for(const value of ((horizontal?decoded?.y:decoded?.x)||[])){if(!categories.some(existing=>String(existing)===String(value)))categories.push(value);}});
  const values=saved.tickvals?.length?saved.tickvals:categories,labels=(saved.ticktext?.length===values.length?saved.ticktext:values.map(compactTickHtml)),wanted=String(category);
  const safeTick=value=>String(value??'').includes('<sup>')?String(value):safeHtml(value).replace(/&lt;br\s*\/?&gt;/gi,'<br>');
  try{Plotly.relayout(g,{[axisKey+'.tickmode']:'array',[axisKey+'.tickvals']:values,[axisKey+'.ticktext']:labels.map((label,index)=>String(values[index])===wanted?'<b>'+safeTick(label)+'</b>':safeTick(label))});}catch(_err){}
  return true;
}
function mergeGeneAnnotations(g,incoming,{replace=false}={}){
  if(!g||!incoming||typeof incoming!=='object')return;if(replace)g.__braGeneAnnotations={};const store=g.__braGeneAnnotations||(g.__braGeneAnnotations={});for(const [gene,value] of Object.entries(incoming)){const key=String(gene||'').trim();if(!key)continue;const record=value&&typeof value==='object'?value:{product:value};store[key]={...(store[key]||{}),...record};}
}
function annotationForGene(g,gene){
  const store=g?.__braGeneAnnotations||{},key=String(gene||'').trim();if(store[key])return store[key];const folded=key.toLocaleLowerCase();const match=Object.keys(store).find(candidate=>candidate.toLocaleLowerCase()===folded);return match?store[match]:{};
}
function networkNodeInfo(g,trace,index){
  const custom=selectionArray(trace?.customdata?.[index])||[],saved=custom[4]&&typeof custom[4]==='object'?custom[4]:{},kind=String(g.layout?.meta?.bra_kind||''),id=String(saved.node_id||custom[1]||custom[2]||''),isTerm=saved.node_kind==='term'||kind==='enrichment_network'||/^GO:\d+$/i.test(id),genes=normalizedGenes(String(custom[3]||'').split(/[\/;,|]+/)),label=String(saved.description||custom[2]||id),degree=Number.isFinite(Number(saved.degree))?Number(saved.degree):networkNodeDegree(g,trace,index);
  if(isTerm)return [`<b>${safeHtml(id)}</b>`,popupField('Term',wrapFullChordLabel(label,40)),popupField('Mapped genes',genes.length),...(saved.adjusted_p!==undefined?[popupField('Adjusted p',statisticText(saved.adjusted_p))]:[]),popupField('Connections',degree)];
  const product=geneProduct(g,id,saved.function||''),module=String(saved.module||'');return [`<b>${safeHtml(id)}</b>`,popupField('Gene function',wrapFullChordLabel(product,40)),...(module?[popupField('Module',safeHtml(module))]:[]),popupField('Connections',degree)];
}
function networkNodeDegree(g,trace,index){
  const x=trace.x?.[index],y=trace.y?.[index];let count=0;for(const edge of (g.data||[])){if(edge.meta?.bra_role!=='edge')continue;for(let i=0;i<(edge.x?.length||0);i++){if(edge.x[i]===null||edge.y?.[i]===null)continue;if(Math.abs(Number(edge.x[i])-Number(x))<1e-9&&Math.abs(Number(edge.y[i])-Number(y))<1e-9)count++;}}return count;
}
function refreshNetworkNodeDetails(g){
  if(!['network','coexpression_network','enrichment_network','gene_term_network'].includes(String(g?.layout?.meta?.bra_kind||'')))return Promise.resolve();
  const indices=[],texts=[];(g.data||[]).forEach((trace,index)=>{if(trace.meta?.bra_role!=='node')return;indices.push(index);texts.push((trace.customdata||[]).map((_row,i)=>networkNodeInfo(g,trace,i).join('<br>')));});
  return indices.length?Promise.resolve(Plotly.restyle(g,{hovertext:texts,hoverinfo:'text'},indices)).catch(()=>{}):Promise.resolve();
}

function geneProduct(g,gene,fallback=''){
  const annotation=annotationForGene(g,gene),candidates=[annotation?.gene_function,annotation?.product,annotation?.Product,annotation?.function,fallback];for(const candidate of candidates){const text=String(candidate??'').trim();if(text&&!['nan','none','na','null'].includes(text.toLocaleLowerCase()))return text;}return 'Function not available';
}
function refreshRankedGeneProducts(g){
  if(g?.layout?.meta?.bra_kind!=='de_gene_rank')return Promise.resolve();const originals=g.__braRankOriginalCustomdata||(g.__braRankOriginalCustomdata={}),indices=[],updates=[];
  (g.data||[]).forEach((trace,index)=>{if(isSelectionOverlay(trace)||!trace?.customdata)return;if(!Object.prototype.hasOwnProperty.call(originals,index))originals[index]=cloneNested(trace.customdata);const customdata=cloneNested(originals[index]);walkSelection(customdata,values=>{const gene=String(values[1]||'').trim();values[6]=geneProduct(g,gene,values[6]);return false;});indices.push(index);updates.push(customdata);});
  if(!indices.length)return Promise.resolve();try{return Promise.resolve(Plotly.restyle(g,{customdata:updates},indices)).catch(()=>{});}catch(_err){return Promise.resolve();}
}
function pointCoordinates(g,match){
  if(!Number.isInteger(match?.curveNumber)||!Number.isInteger(match?.pointNumber))return null;const trace=g.data?.[match.curveNumber],computed=g._fullData?.[match.curveNumber]||trace,x=computed?.x?.[match.pointNumber],y=computed?.y?.[match.pointNumber];if(x===undefined||x===null||y===undefined||y===null)return null;return {trace,computed,x,y};
}
function selectionPointPaperPosition(g,point){const xAxis=g?._fullLayout?.xaxis,yAxis=g?._fullLayout?.yaxis,pixel=(axis,value)=>{try{return Number(axis?.d2p?.(value));}catch(_err){return NaN;}},paper=(axis,value,invert)=>{const domain=Array.isArray(axis?.domain)?axis.domain:[0,1],length=Math.max(1,Number(axis?._length)||1),position=pixel(axis,value),fraction=Number.isFinite(position)?Math.max(0,Math.min(1,position/length)):.5;return invert?domain[1]-fraction*(domain[1]-domain[0]):domain[0]+fraction*(domain[1]-domain[0]);};return {x:paper(xAxis,point.x,false),y:paper(yAxis,point.y,true)};}
function selectionPanelGeometry(g,point,panelPosition=null){const selected=selectionPointPaperPosition(g,point),kind=String(g?.layout?.meta?.bra_kind||''),goDag=kind==='go_dag',enrichmentLane=kind==='enrichment_rich_factor'||kind==='enrichment_dot';if(kind==='enrichment_gene_term_chord'){const size=g?._fullLayout?._size||{},width=Math.max(80,Math.min(260,(Number(size.w)||800)*.84-16)),height=Math.max(60,Math.min(220,(Number(size.h)||600)*.84-16)),xanchor=selected.x>.5?'left':'right',yanchor=selected.y>.55?'bottom':'top',padX=.04,padY=.04,spanX=(width+14)/Math.max(1,Number(size.w)||800),spanY=(height+14)/Math.max(1,Number(size.h)||600),defaultX=xanchor==='left'?.04:.96,defaultY=yanchor==='bottom'?.08:.92,x=Number.isFinite(Number(panelPosition?.x))?Number(panelPosition.x):defaultX,y=Number.isFinite(Number(panelPosition?.y))?Number(panelPosition.y):defaultY;return {selected,panel:{x:Math.max(xanchor==='left'?padX:spanX+padX,Math.min(xanchor==='left'?1-spanX-padX:1-padX,x)),y:Math.max(yanchor==='bottom'?padY:spanY+padY,Math.min(yanchor==='bottom'?1-spanY-padY:1-padY,y))},xanchor,yanchor,width,height};}if(enrichmentLane){const panelX=Math.max(.735,Math.min(.78,Number.isFinite(Number(panelPosition?.x))?Number(panelPosition.x):.745)),panelY=Math.max(.08,Math.min(.92,Number.isFinite(Number(panelPosition?.y))?Number(panelPosition.y):(selected.y>.58?.12:.88)));return {selected,panel:{x:panelX,y:panelY},xanchor:'left',yanchor:panelY>selected.y?'top':'bottom'};}let panelX=Number.isFinite(Number(panelPosition?.x))?Number(panelPosition.x):(selected.x>.5?(goDag?.42:.38):(goDag?.58:.62)),panelY=Number.isFinite(Number(panelPosition?.y))?Number(panelPosition.y):(selected.y>.58?.08:.92),xanchor=panelX>selected.x?'left':'right',yanchor=panelY>selected.y?'top':'bottom';panelX=Math.max(xanchor==='left'?.04:(goDag?.34:.30),Math.min(xanchor==='left'?(goDag?.66:.70):.96,panelX));panelY=Math.max(yanchor==='top'?.32:.04,Math.min(yanchor==='top'?.96:.68,panelY));xanchor=panelX>selected.x?'left':'right';yanchor=panelY>selected.y?'top':'bottom';return {selected,panel:{x:panelX,y:panelY},xanchor,yanchor};}
function functionalSelectionDetails(primary,custom,kind,g){
  if(['network','coexpression_network','enrichment_network','gene_term_network'].includes(kind)){const trace=g.data?.[primary?.match?.curveNumber];return networkNodeInfo(g,trace,primary?.match?.pointNumber);}
  const payload=primary?.payload||{},term=String(payload.term_id||custom[1]||''),label=String(payload.label||custom[2]||term||'Selected functional item'),genes=normalizedGenes(payload.genes?.length?payload.genes:String(custom[3]||'').split(/[\/;,|]+/)),context=Array.isArray(payload.context)?payload.context:custom.slice(4),goDag=kind==='go_dag',compactEnrichment=kind==='enrichment_dot'||kind==='enrichment_rich_factor',details=[`<b>${wrappedHtml(label,goDag?30:(compactEnrichment?30:42),goDag?4:(compactEnrichment?4:3))}</b>`];
  if(kind==='enrichment_gene_term_chord'){
    const geneSelection=term.startsWith('gene:'),panelDetails=[];
    if(geneSelection){
      panelDetails.push(popupField('Gene',wrappedHtml(term.slice(5)||label,32,2)));
      panelDetails.push(popupField('Linked terms',wrappedHtml(String(context[0]||'').split('/').join(', '),32,6)));
      panelDetails.push(popupField('Number of linked terms',statisticText(context[1]??0)));
    }else{
      panelDetails.push(popupField('Term',wrappedHtml(label,32,3)),popupField('Term ID',wrappedHtml(term,32,2)));
      panelDetails.push(popupField('Genes',wrappedHtml(genes.join(', '),32,5)));
      const runtime=custom.length>10,adjusted=runtime?context[1]:context[0],source=runtime?(context[7]||context[6]):context[1],count=runtime?context[0]:context[2];
      panelDetails.push(popupField('Adjusted p',statisticText(adjusted)),popupField('Source / ontology',wrappedHtml(source||'',32,2)),popupField('Number of genes',statisticText(count??genes.length)));
    }
    return panelDetails;
  }
  if(term&&term!==label)details.push(popupField('Term / pathway',wrappedHtml(term,goDag?30:(compactEnrichment?30:38),2)));
  if(genes.length)details.push(popupField('Genes',wrappedHtml(genes.join(', '),goDag?32:(compactEnrichment?30:46),goDag?7:(compactEnrichment?7:6))));
  if(/^enrichment_(?:dot|rich_factor|bar)$/.test(kind)||kind==='multi_contrast_enrichment'){
    if(context[0]!==undefined&&context[0]!==null&&context[0]!=='')details.push(popupField('Number of genes',statisticText(context[0])));
    if(context[1]!==undefined&&context[1]!==null&&context[1]!=='')details.push(popupField('Adjusted p',statisticText(context[1])));
  }else if(kind==='gsea_profile'){
    ['ES','NES','Nominal p','FDR','Pathway size'].forEach((name,index)=>details.push(popupField(name,statisticText(context[index]))));
    details.push(popupField('Leading edge',wrappedHtml(String(context[5]||'').split('/').join(', '),46,6)));
    const products=genes.slice(0,10).map(gene=>{const annotation=annotationForGene(g,gene);return annotation.gene_function||annotation.product||annotation.function?`${gene}: ${annotation.gene_function||annotation.product||annotation.function}`:'';}).filter(Boolean);if(products.length)details.push(popupField('Known gene functions (first 10 genes)',wrappedHtml(products.join('; '),46,6)));
  }else context.slice(0,3).forEach((value,index)=>{if(value!==undefined&&value!==null&&value!=='')details.push(popupField(`Statistic ${index+1}`,Number.isFinite(Number(value))?statisticText(value):wrappedHtml(value,38,2)));});
  return details;
}
function selectedPointLabelPlacement(g,point){
  const xAxis=g?._fullLayout?.xaxis,yAxis=g?._fullLayout?.yaxis,toPixel=(axis,value)=>{try{return Number(axis?.d2p?.(value));}catch(_err){return NaN;}},px=toPixel(xAxis,point.x),py=toPixel(yAxis,point.y),width=Math.max(1,Number(xAxis?._length)||1),height=Math.max(1,Number(yAxis?._length)||1),candidates=[{xshift:30,yshift:28,xanchor:'left',yanchor:'bottom',box:[18,178,-64,-10]},{xshift:-30,yshift:28,xanchor:'right',yanchor:'bottom',box:[-178,-18,-64,-10]},{xshift:30,yshift:-28,xanchor:'left',yanchor:'top',box:[18,178,10,64]},{xshift:-30,yshift:-28,xanchor:'right',yanchor:'top',box:[-178,-18,10,64]}];
  if(!Number.isFinite(px)||!Number.isFinite(py)){const {box:_box,...fallback}=candidates[0];return fallback;}const nearby=[];(g.data||[]).forEach(trace=>{if(isSelectionOverlay(trace)||!Array.isArray(trace?.x)||!Array.isArray(trace?.y)||(trace.xaxis||'x')!==(point.trace.xaxis||'x')||(trace.yaxis||'y')!==(point.trace.yaxis||'y'))return;const stride=Math.max(1,Math.ceil(trace.x.length/5000));for(let index=0;index<trace.x.length;index+=stride){const qx=toPixel(xAxis,trace.x[index]),qy=toPixel(yAxis,trace.y[index]);if(Number.isFinite(qx)&&Number.isFinite(qy)&&Math.abs(qx-px)<190&&Math.abs(qy-py)<76)nearby.push([qx-px,qy-py]);}});const chosen=candidates.map(candidate=>{const [x0,x1,y0,y1]=candidate.box;let score=nearby.reduce((sum,[dx,dy])=>sum+(dx>=x0&&dx<=x1&&dy>=y0&&dy<=y1?1:0),0),left=px+Math.min(x0,x1),right=px+Math.max(x0,x1),top=py+Math.min(y0,y1),bottom=py+Math.max(y0,y1);if(left<4)score+=(4-left)/8;if(right>width-4)score+=(right-width+4)/8;if(top<4)score+=(4-top)/8;if(bottom>height-4)score+=(bottom-height+4)/8;return {candidate,score};}).sort((a,b)=>a.score-b.score)[0].candidate,{box:_box,...placement}=chosen;return placement;
}
function persistentSelectionAnnotations(g){
  const primary=g?.__braPrimarySelection,base=(Array.isArray(g?.layout?.annotations)?g.layout.annotations:[]).filter(item=>String(item?.name||'')!=='BRA_RANK_SELECTION'&&!String(item?.name||'').startsWith('BRA_SELECTION_INFO'));if(!primary)return base;
  const point=pointCoordinates(g,primary.match);if(!point)return base;const {trace,x,y}=point,custom=selectionArray(trace?.customdata?.[primary.match.pointNumber])||[],gene=String(primary.gene||custom[1]||''),kind=String(g.layout?.meta?.bra_kind||''),product=geneProduct(g,gene,kind==='de_gene_rank'?custom[6]:'');
  if(rankedSelectionPlot(g)){
    const placement=selectedPointLabelPlacement(g,point);
    base.push({name:'BRA_RANK_SELECTION',x,y,xref:'x',yref:'y',text:'<b>'+safeHtml(gene)+'</b>',showarrow:false,...placement,bgcolor:'rgba(255,255,255,.94)',bordercolor:'rgba(0,0,0,0)',borderwidth:0,borderpad:3,align:placement.xanchor==='right'?'right':'left',visible:window.__braShowPlotLabels!==false,font:{color:'#1e2a22',size:14}});
  }
  if(selectionInfoEnabled()&&(rankedSelectionPlot(g)||kind==='de_ma')){
    const details=kind==='de_gene_rank'
      ?[`<b>${wrappedHtml(gene,34,2)}</b>`,wrappedHtml(product,42,4),popupField('Contrast',wrappedHtml(custom[4]||'',34,2)),popupField('Rank',statisticText(custom[5]??x)),popupField('Signed score',statisticText(y)),...(custom.length>7?[popupField('Original log₂ FC',statisticText(custom[7])),popupField('Shrunken log₂ FC',statisticText(custom[8]))]:[])]
      :rankedSelectionPlot(g)?[`<b>${wrappedHtml(gene,34,2)}</b>`,wrappedHtml(product,42,4),popupField(String(custom[4]||'First contrast').replace(/\bversus\b/g,'vs'),statisticText(x)),popupField(String(custom[5]||'Second contrast').replace(/\bversus\b/g,'vs'),statisticText(y)),popupField('Status',safeHtml(custom[6]||'')),popupField('Adjusted p, first contrast',statisticText(custom[7])),popupField('Adjusted p, second contrast',statisticText(custom[8]))]
      :[`<b>${wrappedHtml(gene,34,2)}</b>`,wrappedHtml(product,42,4),popupField('Mean expression',statisticText(custom[5]??x)),popupField('Displayed log₂ fold change',statisticText(y)),popupField('Original log₂ FC',statisticText(custom[6]??y)),popupField('Adjusted p',statisticText(custom[7])),popupField('Status',wrappedHtml(custom[4]||'',28,2))];
    const geometry=selectionPanelGeometry(g,point,g.__braSelectionPanelPosition);base.push({name:'BRA_SELECTION_INFO_PANEL',x:geometry.panel.x,y:geometry.panel.y,xref:'paper',yref:'paper',text:details.filter(Boolean).join('<br>'),showarrow:false,xanchor:geometry.xanchor,yanchor:geometry.yanchor,align:'left',bgcolor:'rgba(255,255,255,.97)',bordercolor:'#6a8f7d',borderwidth:1,borderpad:6,font:{color:'#1e2a22',size:12},captureevents:true});
  }else if(selectionInfoEnabled()&&primary.payload){
    const details=functionalSelectionDetails(primary,custom,kind,g),geometry=selectionPanelGeometry(g,point,g.__braSelectionPanelPosition),panel={name:'BRA_SELECTION_INFO_PANEL',x:geometry.panel.x,y:geometry.panel.y,xref:'paper',yref:'paper',text:details.filter(Boolean).join('<br>'),showarrow:false,xanchor:geometry.xanchor,yanchor:geometry.yanchor,align:'left',bgcolor:'rgba(255,255,255,.97)',bordercolor:'#6a8f7d',borderwidth:1,borderpad:6,font:{color:'#1e2a22',size:12},captureevents:true};if(kind==='enrichment_dot'||kind==='enrichment_rich_factor')panel.width=180;if(kind==='enrichment_gene_term_chord'){panel.width=geometry.width;panel.height=geometry.height;}base.push(panel);
  }
  return base;
}
function persistentSelectionShapes(g){return (Array.isArray(g?.layout?.shapes)?g.layout.shapes:[]).filter(item=>String(item?.name||'')!=='BRA_SELECTION_INFO_POINTER');}
function refreshPersistentSelection(g){
  if(!g?.__braPrimarySelection)return Promise.resolve();const annotations=persistentSelectionAnnotations(g),shapes=persistentSelectionShapes(g,annotations);try{return Promise.resolve(Plotly.relayout(g,{annotations,shapes})).catch(()=>{});}catch(_err){return Promise.resolve();}
}
function markerValueAt(value,index){if(Array.isArray(value)||ArrayBuffer.isView(value))return value[index];return value;}
function topPointMarker(trace,computed,index){
  const marker=trace?.marker||computed?.marker||{},rawColor=markerValueAt(marker.color,index),rawSymbol=markerValueAt(marker.symbol,index),rawSize=Number(markerValueAt(marker.size,index)),color=typeof rawColor==='string'&&rawColor.trim()&&!Number.isFinite(Number(rawColor))?rawColor:'#7b2cbf';
  return {size:Math.max(7,Math.min(14,Number.isFinite(rawSize)?rawSize:9)),symbol:typeof rawSymbol==='string'&&rawSymbol?rawSymbol:'circle',color,opacity:1,line:{width:1.4,color:'#ffffff'}};
}
function pointOverlay(g,match,{ranked=false}={}){
  const point=pointCoordinates(g,match);if(!point)return Promise.resolve();const {trace,computed,x,y}=point,sourceType=String(trace?.type||computed?.type||'').toLowerCase(),renderer=sourceType==='scattergl'?'scattergl':'scatter',axes={xaxis:trace?.xaxis||'x',yaxis:trace?.yaxis||'y'},meta=ranked?'BRA_RANK_SELECTION_OVERLAY':'BRA_SELECTION_OVERLAY',base={type:renderer,mode:'markers',x:[x],y:[y],...axes,meta,showlegend:false,hoverinfo:'skip'},overlays=ranked?[{...base,marker:{size:40,symbol:'circle-open',color:'#f0a202',line:{width:4,color:'#f0a202'}}},{...base,marker:{size:27,symbol:'circle-open',color:'#7b2cbf',line:{width:5,color:'#7b2cbf'}}},{...base,marker:{size:8,symbol:'diamond',color:'#7b2cbf',line:{width:1,color:'#7b2cbf'}}}]:[{...base,marker:{size:32,symbol:'circle-open',color:'#f0a202',line:{width:4,color:'#f0a202'}}},{...base,marker:{size:22,symbol:'circle-open',color:'#7b2cbf',line:{width:4,color:'#7b2cbf'}}},{...base,marker:topPointMarker(trace,computed,match.pointNumber)}];
  try{return Promise.resolve(Plotly.addTraces(g,overlays)).catch(()=>{});}catch(_err){return Promise.resolve();}
}
function rankedSelectionPlot(g){return g?.layout?.meta?.bra_kind==='de_gene_rank'||/fold_change_comparison_interactive\.html$/.test(decodeURIComponent(location.pathname).replaceAll(' ','_'));}
function emphasizeRankedGene(g,match,gene){
  if(!rankedSelectionPlot(g)||!Number.isInteger(match?.pointNumber))return Promise.resolve();
  const revision=Number(g.__braSelectionRevision||0);g.__braHasSelection=true;g.__braSelectedGenes=[gene];g.__braPrimarySelection={match:{curveNumber:Number(match.curveNumber),pointNumber:Number(match.pointNumber)},gene:String(gene||'')};
  if(revision!==Number(g.__braSelectionRevision||0))return Promise.resolve();return pointOverlay(g,match,{ranked:true}).then(()=>revision===Number(g.__braSelectionRevision||0)?refreshPersistentSelection(g):null);
}
function walkSelection(custom,visit,path=[]){if(!Array.isArray(custom))return false;if(custom[0]==='BRA_SELECTION')return visit(custom,path)===true;for(let index=0;index<custom.length;index++){if(walkSelection(custom[index],visit,path.concat(index)))return true;}return false;}
function traceHasSelections(trace){if(!trace||isSelectionOverlay(trace))return false;let found=false;walkSelection(trace.customdata,()=>{found=true;return true;});return found;}
function selectionTraceIndices(g){const length=(g?.data||[]).length,cache=g?.__braSelectionTraceCache;if(cache?.length===length)return cache.indices;const indices=[];(g?.data||[]).forEach((trace,index)=>{if(traceHasSelections(trace))indices.push(index);});if(g)g.__braSelectionTraceCache={length,indices};return indices;}
function rememberCircosSelectionVisual(g){if(g.__braCircosSelectionVisual)return g.__braCircosSelectionVisual;const traces={};selectionTraceIndices(g).forEach(index=>{const trace=g.data?.[index];if(String(trace?.type||'').toLowerCase()!=='barpolar')return;traces[index]={color:cloneNested(trace.marker?.line?.color??'rgba(255,255,255,.88)'),width:cloneNested(trace.marker?.line?.width??.7)};});const annotationFonts=(g.layout?.annotations||[]).map(annotation=>cloneNested(annotation?.font||{}));return g.__braCircosSelectionVisual={traces,annotationFonts};}
async function restoreCircosSelectionVisual(g){const saved=g?.__braCircosSelectionVisual;if(!saved)return;const jobs=[];for(const [rawIndex,style] of Object.entries(saved.traces)){const index=Number(rawIndex);try{jobs.push(Promise.resolve(Plotly.restyle(g,{'marker.line.color':[cloneNested(style.color)],'marker.line.width':[cloneNested(style.width)]},[index])));}catch(_err){}}const update={};(g.layout?.annotations||[]).forEach((_annotation,index)=>{if(saved.annotationFonts[index])update[`annotations[${index}].font`]=cloneNested(saved.annotationFonts[index]);});if(Object.keys(update).length)try{jobs.push(Promise.resolve(Plotly.relayout(g,update)));}catch(_err){}await Promise.allSettled(jobs);}
async function applyCircosSelectionVisual(g,byTrace){const saved=rememberCircosSelectionVisual(g),selectedTerms=new Set();for(const [traceIndex,points] of byTrace.entries()){const trace=g.data?.[traceIndex];for(const point of points||[]){const custom=selectionArray(trace?.customdata?.[point]);if(custom?.[0]==='BRA_SELECTION')selectedTerms.add(String(custom[1]||''));}}const jobs=[];for(const [rawIndex,style] of Object.entries(saved.traces)){const index=Number(rawIndex),trace=g.data?.[index],count=Array.isArray(trace?.customdata)?trace.customdata.length:0,colors=[],widths=[];for(let point=0;point<count;point++){const custom=selectionArray(trace.customdata[point]),selected=custom?.[0]==='BRA_SELECTION'&&selectedTerms.has(String(custom[1]||''));colors.push(selected?'#7b2cbf':markerValueAt(style.color,point));widths.push(selected?2.8:Number(markerValueAt(style.width,point))||.7);}try{jobs.push(Promise.resolve(Plotly.restyle(g,{'marker.line.color':[colors],'marker.line.width':[widths]},[index])));}catch(_err){}}const labelTerms=Array.isArray(g.layout?.meta?.bra_circos_label_terms)?g.layout.meta.bra_circos_label_terms:[],update={};let labelIndex=0;(g.layout?.annotations||[]).forEach((annotation,index)=>{const name=String(annotation?.name||'');if(!name.startsWith('BRA_CIRCOS_TERM_'))return;const selected=selectedTerms.has(name==='BRA_CIRCOS_TERM_LABEL'?String(labelTerms[labelIndex++]||''):name.slice('BRA_CIRCOS_TERM_'.length)),base=saved.annotationFonts[index]||annotation.font||{};update[`annotations[${index}].font`]={...cloneNested(base),color:selected?'#7b2cbf':(base.color||'#34483c'),size:(Number(base.size)||8)+(selected?1:0)};});if(Object.keys(update).length)try{jobs.push(Promise.resolve(Plotly.relayout(g,update)));}catch(_err){}await Promise.allSettled(jobs);}
const CHORD_RADIUS=1.12,CHORD_TERM_LINK_RADIUS=CHORD_RADIUS-.032,CHORD_LABEL_RADIUS=1.18;
function chordRelationshipCurve(relationship){const termAngle=Number(relationship?.[2]),geneAngle=Number(relationship?.[3]);if(!Number.isFinite(termAngle)||!Number.isFinite(geneAngle))return null;const point=(angle,radius)=>{const radians=angle*Math.PI/180;return [radius*Math.cos(radians),radius*Math.sin(radians)];},term=point(termAngle,CHORD_TERM_LINK_RADIUS),gene=point(geneAngle,CHORD_RADIUS),controlGene=gene.map(value=>value*.28),controlTerm=term.map(value=>value*.28),x=[],y=[];for(let index=0;index<24;index++){const t=index/23,one=1-t;x.push(one**3*gene[0]+3*one**2*t*controlGene[0]+3*one*t**2*controlTerm[0]+t**3*term[0]);y.push(one**3*gene[1]+3*one**2*t*controlGene[1]+3*one*t**2*controlTerm[1]+t**3*term[1]);}return {x,y};}
const CHORD_QUALITATIVE_PALETTES={Plotly:['#636EFA','#EF553B','#00CC96','#AB63FA','#FFA15A','#19D3F3','#FF6692','#B6E880','#FF97FF','#FECB52'],D3:['#1F77B4','#FF7F0E','#2CA02C','#D62728','#9467BD','#8C564B','#E377C2','#7F7F7F','#BCBD22','#17BECF'],Set3:['#8DD3C7','#FFFFB3','#BEBADA','#FB8072','#80B1D3','#FDB462','#B3DE69','#FCCDE5','#D9D9D9','#BC80BD','#CCEBC5','#FFED6F'],Dark24:['#2E91E5','#E15F99','#1CA71C','#FB0D0D','#DA16FF','#222A2A','#B68100','#750D86','#EB663B','#511CFB','#00A08B','#FB00D1','#FC0080','#B2828D','#6C7C32','#778AAE','#862A16','#A777F1','#620042','#1616A7','#DA60CA','#6C4516','#0D2A63','#AF0038'],Alphabet:['#AA0DFE','#3283FE','#85660D','#782AB6','#565656','#1C8356','#16FF32','#F7E1A0','#E2E2E2','#1CBE4F','#C4451C','#DEA0FD','#FE00FA','#325A9B','#FEAF16','#F8A19F','#90AD1C','#F6222E','#1CFFCE','#2ED9FF','#B10DA1','#C075A6','#FC1CBF','#B00068','#FBE426','#FA0087']};
function chordPalette(name){return CHORD_QUALITATIVE_PALETTES[String(name||'Plotly')]||CHORD_QUALITATIVE_PALETTES.Plotly;}
function chordGeneColor(gene,paletteName='Plotly'){const palette=chordPalette(paletteName),text=String(gene||'');let hash=0;for(let index=0;index<text.length;index++)hash+=(index+1)*text.charCodeAt(index);return palette[Math.abs(hash)%palette.length];}
function rememberChordSelectionVisual(g){if(g.__braChordSelectionVisual)return g.__braChordSelectionVisual;const saved={termSectors:[],geneSectors:[],linkTraces:[],sectorStyles:{},linkStyles:{},annotationFonts:{},overlay:null};(g.data||[]).forEach((trace,index)=>{const role=String(traceMeta(trace).bra_role||'');if(role==='chord_term_sector'||role==='chord_gene_sector'){(role==='chord_term_sector'?saved.termSectors:saved.geneSectors).push(index);saved.sectorStyles[index]={color:trace.line?.color,width:trace.line?.width,opacity:trace.opacity};}else if(role==='chord_gene_links'){saved.linkTraces.push(index);saved.linkStyles[index]={color:trace.line?.color,width:trace.line?.width,opacity:trace.opacity};}else if(role==='chord_selection_overlay')saved.overlay=index;});(g.layout?.annotations||[]).forEach((annotation,index)=>{const name=String(annotation?.name||'');if(name.startsWith('BRA_CHORD_TERM_LABEL::')||name.startsWith('BRA_CHORD_GENE_LABEL::'))saved.annotationFonts[index]=cloneNested(annotation.font||{});});return g.__braChordSelectionVisual=saved;}
function styleChordLabelNodes(g,selectedTerms=new Set(),selectedGenes=new Set()){const groups=[...(g?.querySelectorAll?.('.infolayer .annotation')||[])],annotations=Array.isArray(g?.layout?.annotations)?g.layout.annotations:[],selection=g?.__braChordSelectionColor||'#7b2cbf';groups.forEach((group,index)=>{const name=String(annotations[index]?.name||''),term='BRA_CHORD_TERM_LABEL::',gene='BRA_CHORD_GENE_LABEL::';if(!name.startsWith(term)&&!name.startsWith(gene))return;const selected=name.startsWith(term)?selectedTerms.has(name.slice(term.length)):selectedGenes.has(name.slice(gene.length));group.querySelectorAll('text').forEach(text=>{if(selected){text.style.setProperty('fill',selection,'important');text.style.setProperty('font-weight','700','important');}else{text.style.removeProperty('fill');text.style.removeProperty('font-weight');}});});}
async function restoreChordSelectionVisual(g){const saved=g?.__braChordSelectionVisual;if(!saved)return;const jobs=[];try{const sectors=[...saved.termSectors,...saved.geneSectors];if(sectors.length)jobs.push(Promise.resolve(Plotly.restyle(g,{opacity:sectors.map(index=>saved.sectorStyles[index]?.opacity??1),'line.width':sectors.map(index=>saved.sectorStyles[index]?.width??14),'line.color':sectors.map(index=>saved.sectorStyles[index]?.color)},sectors)));if(saved.linkTraces.length)jobs.push(Promise.resolve(Plotly.restyle(g,{opacity:saved.linkTraces.map(index=>saved.linkStyles[index]?.opacity??.42),'line.width':saved.linkTraces.map(index=>saved.linkStyles[index]?.width??2.4),'line.color':saved.linkTraces.map(index=>saved.linkStyles[index]?.color)},saved.linkTraces)));if(Number.isInteger(saved.overlay))jobs.push(Promise.resolve(Plotly.restyle(g,{x:[[]],y:[[]],opacity:0,'line.color':g.__braChordSelectionColor||'#7b2cbf'},[saved.overlay])));const updates={};for(const [rawIndex,font] of Object.entries(saved.annotationFonts||{}))updates[`annotations[${Number(rawIndex)}].font`]=cloneNested(font);if(Object.keys(updates).length)jobs.push(Promise.resolve(Plotly.relayout(g,updates)));}catch(_err){}await Promise.allSettled(jobs);g.__braChordActiveSelection=null;styleChordLabelNodes(g);}
async function applyChordSelectionVisual(g,byTrace){const saved=rememberChordSelectionVisual(g),selection=g?.__braChordSelectionColor||'#7b2cbf',directTerms=new Set(),directGenes=new Set();for(const [index,points] of byTrace.entries()){if(!(points||[]).length)continue;const meta=traceMeta(g.data?.[index]),role=String(meta.bra_role||'');if(role==='chord_term_sector'&&meta.bra_term)directTerms.add(String(meta.bra_term));else if(role==='chord_gene_sector'&&meta.bra_gene)directGenes.add(String(meta.bra_gene));}const useGenes=directGenes.size>0,relationships=Array.isArray(g.layout?.meta?.bra_chord_relationships)?g.layout.meta.bra_chord_relationships:[],selectedTerms=new Set(useGenes?[]:directTerms),selectedGenes=new Set(useGenes?directGenes:[]),selectedRelationships=[];for(const relationship of relationships){const term=String(relationship?.[0]||''),gene=String(relationship?.[1]||'');if((useGenes&&directGenes.has(gene))||(!useGenes&&directTerms.has(term))){selectedRelationships.push(relationship);if(term)selectedTerms.add(term);if(gene)selectedGenes.add(gene);}}g.__braChordActiveSelection={terms:selectedTerms,genes:selectedGenes};const sectors=[...saved.termSectors,...saved.geneSectors],indices=[...sectors,...saved.linkTraces],opacity=[],width=[],color=[],jobs=[];
  for(const index of sectors){
    const meta=traceMeta(g.data?.[index]),active=(meta.bra_term&&selectedTerms.has(String(meta.bra_term)))||(meta.bra_gene&&selectedGenes.has(String(meta.bra_gene)));
    opacity.push(active?1:.14);width.push(active?18:14);color.push(active?selection:saved.sectorStyles[index]?.color);
  }
  for(const index of saved.linkTraces){
    const active=useGenes&&selectedGenes.has(String(traceMeta(g.data?.[index]).bra_gene||''));
    opacity.push(active ? .92 : .12);width.push(active?4:2.4);color.push(saved.linkStyles[index]?.color);
  }
  try{const updates={};(g.layout?.annotations||[]).forEach((annotation,index)=>{const name=String(annotation?.name||''),termPrefix='BRA_CHORD_TERM_LABEL::',genePrefix='BRA_CHORD_GENE_LABEL::';if(!name.startsWith(termPrefix)&&!name.startsWith(genePrefix))return;const selected=name.startsWith(termPrefix)?selectedTerms.has(name.slice(termPrefix.length)):selectedGenes.has(name.slice(genePrefix.length)),base=saved.annotationFonts?.[index]||annotation.font||{};updates[`annotations[${index}].font`]={...cloneNested(base),color:selected?selection:(base.color||'#34483c'),size:(Number(base.size)||8)+(selected?1:0)};});if(indices.length)jobs.push(Promise.resolve(Plotly.update(g,{opacity,'line.width':width,'line.color':color},updates,indices)));if(Number.isInteger(saved.overlay)){const x=[],y=[];if(!useGenes)for(const relationship of selectedRelationships){const curve=chordRelationshipCurve(relationship);if(!curve)continue;x.push(...curve.x,null);y.push(...curve.y,null);}jobs.push(Promise.resolve(Plotly.restyle(g,{x:[x],y:[y],opacity:x.length?1:0,'line.color':selection},[saved.overlay])));}}catch(_err){}await Promise.allSettled(jobs);styleChordLabelNodes(g,selectedTerms,selectedGenes);}
async function applyExclusiveSelection(g,byTrace){suppressDeselect(g);const indices=selectionTraceIndices(g),kind=String(g?.layout?.meta?.bra_kind||'');if(kind==='enrichment_circos')await applyCircosSelectionVisual(g,byTrace);else if(kind==='enrichment_gene_term_chord')await applyChordSelectionVisual(g,byTrace);else{for(const index of indices){const points=[...new Set(byTrace.get(index)||[])];try{await Promise.resolve(Plotly.restyle(g,{selectedpoints:[points]},[index]));}catch(_err){}}}g.__braSelectedTraceIndices=new Set([...byTrace.entries()].filter(([_index,points])=>points?.length).map(([index])=>index));}
async function applyPiePullSelection(g,byTrace){
  const originalPull={};for(const [traceIndex,rawPoints] of byTrace.entries()){const trace=g.data?.[traceIndex];if(String(trace?.type||'').toLowerCase()!=='pie')continue;const points=new Set((rawPoints||[]).filter(Number.isInteger)),original=Array.isArray(trace.pull)?[...trace.pull]:Array.from({length:trace.labels?.length||trace.values?.length||0},()=>Number(trace.pull)||0),pulled=original.map((value,index)=>points.has(index)?Math.max(.12,Number(value)||0):Number(value)||0);originalPull[traceIndex]=original;try{await Promise.resolve(Plotly.restyle(g,{pull:[pulled]},[traceIndex]));}catch(_err){}}
  g.__braPiePullState=Object.keys(originalPull).length?originalPull:null;return Boolean(g.__braPiePullState);
}
function highlightGenes(g,requested,annotations={}){
  if(String(g.layout?.meta?.bra_kind||'').startsWith('gsea_'))return focusGsea(g,{genes:normalizedGenes(requested)});
  mergeGeneAnnotations(g,annotations);
  const genes=normalizedGenes(requested);if(!genes.length||!Array.isArray(g.data))return;
  const revision=Number(g.__braSelectionRevision||0)+1;g.__braSelectionRevision=revision;g.__braHasSelection=false;cancelSelectionHover(g);
  const work=async()=>{
    await clearSelectionVisuals(g,{preserveRevision:true});if(revision!==Number(g.__braSelectionRevision||0))return;
    if(genes.length===1){const single=singleGeneExpression(g,genes[0]);if(single){await Promise.resolve(single);return;}}
    const heatmap=selectedGeneHeatmap(g,genes);if(heatmap){await Promise.resolve(heatmap);return;}
    const wanted=new Set(genes),matches=[];
    for(let ti=0;ti<g.data.length;ti++){
      const trace=g.data[ti];if(!trace||trace.visible===false||!Array.isArray(trace.customdata))continue;
      walkSelection(trace.customdata,(custom,path)=>{if(pointGenes(custom).some(gene=>wanted.has(gene))){matches.push({curveNumber:ti,pointNumber:path.length===1?path[0]:(path.length===2?[path[1],path[0]]:path)});}return false;});
    }
    const byTrace=new Map();for(const match of matches){if(Number.isInteger(match.pointNumber)){if(!byTrace.has(match.curveNumber))byTrace.set(match.curveNumber,[]);byTrace.get(match.curveNumber).push(match.pointNumber);}}
    await applyExclusiveSelection(g,byTrace);const piePulled=await applyPiePullSelection(g,byTrace);
    if(revision!==Number(g.__braSelectionRevision||0))return;if(matches.length){g.__braHasSelection=true;g.__braSelectedGenes=genes;const primary=matches[0],firstTrace=g.data?.[primary.curveNumber],isBar=String(firstTrace?.type||'')==='bar',isPie=String(firstTrace?.type||'').toLowerCase()==='pie',kind=String(g?.layout?.meta?.bra_kind||'');if(rankedSelectionPlot(g))await emphasizeRankedGene(g,primary,genes[0]);else if(kind==='de_ma'){g.__braPrimarySelection={match:{curveNumber:primary.curveNumber,pointNumber:primary.pointNumber},gene:genes[0]};await pointOverlay(g,primary);await refreshPersistentSelection(g);}else if(isBar){emphasizeBarCategory(g,primary.curveNumber,primary.pointNumber);}if(revision!==Number(g.__braSelectionRevision||0))return;if(selectionInfoEnabled()&&!rankedSelectionPlot(g)&&kind!=='de_ma'&&!isBar&&!isPie)scheduleSelectionHover(g,primary);else cancelSelectionHover(g);}else g.__braHasSelection=piePulled;
  };
  g.__braSelectionWork=Promise.resolve(g.__braSelectionWork).catch(()=>{}).then(work);
}
function highlightGene(g,gene,annotations={}){highlightGenes(g,[gene],annotations);}
function highlightTerms(g,requested){
  if(String(g.layout?.meta?.bra_kind||'').startsWith('gsea_'))return focusGsea(g,{terms:normalizedGenes(requested)});
  const terms=new Set(normalizedGenes(requested));if(!terms.size||!Array.isArray(g?.data))return;const meta=g.layout?.meta||{},landscape=meta.bra_kind==='go_landscape',activeView=g.__braView||'gene_length';
  if(landscape&&activeView==='categories'){for(const term of [...terms])for(const category of (meta.bra_term_categories?.[term]||[]))terms.add(String(category));}
  const revision=Number(g.__braSelectionRevision||0)+1;g.__braSelectionRevision=revision;const work=async()=>{await clearSelectionVisuals(g,{preserveRevision:true});if(revision!==Number(g.__braSelectionRevision||0))return;const byTrace=new Map();
    if(landscape&&activeView==='gene_length'){
      const selectedGenes=new Set([...terms].flatMap(term=>meta.bra_term_genes?.[term]||[]));
      (g.data||[]).forEach((trace,index)=>{if(traceMeta(trace).bra_role!=='gene_length')return;const bins=meta.bra_gene_length_bin_genes||[],points=bins.map((genes,point)=>Array.isArray(genes)&&genes.some(gene=>selectedGenes.has(String(gene)))?point:null).filter(Number.isInteger);if(points.length)byTrace.set(index,points);});
    }
    for(let traceIndex=0;traceIndex<g.data.length;traceIndex++){const trace=g.data[traceIndex];if(!trace?.customdata)continue;const points=[];walkSelection(trace.customdata,(custom,path)=>{if(terms.has(String(custom[1]||''))&&path.length===1)points.push(path[0]);return false;});if(points.length)byTrace.set(traceIndex,[...new Set([...(byTrace.get(traceIndex)||[]),...points])]);}
    if(byTrace.size)await applyExclusiveSelection(g,byTrace);const piePulled=await applyPiePullSelection(g,byTrace);g.__braHasSelection=Boolean(byTrace.size||piePulled);if(byTrace.size){const [curveNumber,points]=[...byTrace.entries()].find(([index])=>String(g.data?.[index]?.type||'').toLowerCase()!=='pie')||[null,[]];if(Number.isInteger(curveNumber)&&points.length)scheduleSelectionHover(g,{curveNumber,pointNumber:points[0]});}
  };g.__braSelectionWork=Promise.resolve(g.__braSelectionWork).catch(()=>{}).then(work);
}
// Directional quadrants use the signs of the displayed axes, independently of
// adjusted-p cutoffs. Zero lies on an axis and belongs to neither direction.
const FC_QUADRANTS=[{id:'up_up',label:'Up–Up',x:1,y:1},{id:'up_down',label:'Up–Down',x:1,y:-1},{id:'down_down',label:'Down–Down',x:-1,y:-1},{id:'down_up',label:'Down–Up',x:-1,y:1}];
function foldComparisonPlot(g){return String(g?.layout?.meta?.bra_filename||decodeURIComponent(location.pathname.split('/').pop()||'')).replaceAll(' ','_')==='fold_change_comparison_interactive.html';}
function foldQuadrantMembers(g){
  const groups=new Map(FC_QUADRANTS.map(q=>[q.id,{...q,genes:new Set(),byTrace:new Map()}]));
  (g.data||[]).forEach((trace,ti)=>{if(trace.visible===false||trace.visible==='legendonly'||isSelectionOverlay(trace))return;const computed=g._fullData?.[ti]||trace;for(let i=0;i<(trace.customdata?.length||0);i++){const x=computed.x?.[i],y=computed.y?.[i];if(x==null||y==null||!Number.isFinite(Number(x))||!Number.isFinite(Number(y))||Number(x)===0||Number(y)===0)continue;const genes=pointGenes(trace.customdata[i]);if(!genes.length)continue;const key=(Number(x)>0?'up':'down')+'_'+(Number(y)>0?'up':'down'),group=groups.get(key);genes.forEach(gene=>group.genes.add(gene));if(!group.byTrace.has(ti))group.byTrace.set(ti,[]);group.byTrace.get(ti).push(i);}});
  return groups;
}
function vennRegionCircles(g){return (g.layout?.shapes||[]).filter(shape=>String(shape.name||'').startsWith('BRA_VENN_SET_')).map(shape=>({x:(Number(shape.x0)+Number(shape.x1))/2,y:(Number(shape.y0)+Number(shape.y1))/2,r:(Number(shape.x1)-Number(shape.x0))/2,color:shape.fillcolor}));}
function vennRegionData(g,id){for(let ti=0;ti<(g.data?.length||0);ti++){const trace=g.data[ti];for(let i=0;i<(trace.customdata?.length||0);i++){const custom=trace.customdata[i];if(custom?.[0]==='BRA_SELECTION'&&String(custom[1])===id)return {custom,point:{curveNumber:ti,pointNumber:i}};}}return null;}
function vennRegionPath(circles,bits){
  // Split circle boundaries at their intersections, keep only the arcs bounding
  // this Boolean region, then join them. Sampling is <1 degree; no membership
  // or gene data is approximated. The shape also survives Plotly image export.
  const tau=2*Math.PI,arcs=[],normalize=a=>(a%tau+tau)%tau,at=(c,a)=>[c.x+c.r*Math.cos(a),c.y+c.r*Math.sin(a)];
  circles.forEach((circle,index)=>{const angles=[0];circles.forEach((other,j)=>{if(j===index)return;const dx=other.x-circle.x,dy=other.y-circle.y,d=Math.hypot(dx,dy);if(d<=Math.abs(circle.r-other.r)||d>=circle.r+other.r)return;const direction=Math.atan2(dy,dx),delta=Math.acos(Math.max(-1,Math.min(1,(circle.r*circle.r+d*d-other.r*other.r)/(2*circle.r*d))));angles.push(normalize(direction-delta),normalize(direction+delta));});angles.sort((a,b)=>a-b);const unique=angles.filter((a,i)=>!i||a-angles[i-1]>1e-9);unique.forEach((start,i)=>{const end=i+1<unique.length?unique[i+1]:unique[0]+tau,mid=at(circle,(start+end)/2);if(!circles.every((other,j)=>j===index||(Math.hypot(mid[0]-other.x,mid[1]-other.y)<other.r)===bits[j]))return;const a=bits[index]?start:end,b=bits[index]?end:start,steps=Math.max(2,Math.ceil(Math.abs(b-a)*60)),points=Array.from({length:steps+1},(_,n)=>at(circle,a+(b-a)*n/steps));arcs.push(points);});});
  const loops=[];while(arcs.length){const points=arcs.shift(),first=points[0];let last=points.at(-1);while(Math.hypot(last[0]-first[0],last[1]-first[1])>1e-7){const index=arcs.findIndex(arc=>Math.hypot(arc[0][0]-last[0],arc[0][1]-last[1])<1e-7);if(index<0)return '';points.push(...arcs.splice(index,1)[0].slice(1));last=points.at(-1);}loops.push('M '+points.map(point=>point.map(n=>Number(n.toFixed(7))).join(',')).join(' L ')+' Z');}
  return loops.join(' ');
}
function vennRegionColor(circles,bits){const colors=circles.filter((_c,i)=>bits[i]).map(c=>String(c.color||'#2f8f83')).filter(c=>/^#[0-9a-f]{6}$/i.test(c));if(!colors.length)return '#2f8f83';return '#'+[1,3,5].map(offset=>Math.round(colors.reduce((sum,c)=>sum+parseInt(c.slice(offset,offset+2),16),0)/colors.length).toString(16).padStart(2,'0')).join('');}
function foldGuideShapes(g,base,corner){
  const xa=g._fullLayout.xaxis,ya=g._fullLayout.yaxis,xr=corner.update['xaxis.range']||xa.range,yr=corner.update['yaxis.range']||ya.range,xmin=Math.min(...xr),xmax=Math.max(...xr),ymin=Math.min(...yr),ymax=Math.max(...yr),width=xa._length,height=ya._length,boxes=[];
  for(const q of FC_QUADRANTS){const w=corner.boxWidth+4,h=corner.boxHeight+4,x0=q.x>0?width-10-w:10,x1=x0+w,y0=q.y>0?10:height-10-h,y1=y0+h;boxes.push({xmin:xmin+Math.max(0,x0-6)/width*(xmax-xmin),xmax:xmin+Math.min(width,x1+6)/width*(xmax-xmin),ymin:ymax-Math.min(height,y1+6)/height*(ymax-ymin),ymax:ymax-Math.max(0,y0-6)/height*(ymax-ymin)});}
  const diagonal=s=>s.type==='line'&&(!s.xref||s.xref==='x')&&(!s.yref||s.yref==='y')&&Number(s.x0)!==Number(s.x1)&&Number(s.y0)!==Number(s.y1)&&(Math.abs(Number(s.y0)-Number(s.x0))<1e-7&&Math.abs(Number(s.y1)-Number(s.x1))<1e-7||Math.abs(Number(s.y0)+Number(s.x0))<1e-7&&Math.abs(Number(s.y1)+Number(s.x1))<1e-7),old=base.filter(s=>String(s.legendgroup||'').startsWith('BRA_FC_GUIDE_')),shapes=base.filter(s=>!String(s.legendgroup||'').startsWith('BRA_FC_GUIDE_')&&!diagonal(s));
  for(const sign of [1,-1]){const group=sign===1?'BRA_FC_GUIDE_EQUAL':'BRA_FC_GUIDE_OPPOSITE',lo=Math.max(xmin,sign===1?ymin:-ymax),hi=Math.min(xmax,sign===1?ymax:-ymin);let pieces=lo<hi?[[lo,hi]]:[];for(const box of boxes){const a=Math.max(box.xmin,sign===1?box.ymin:-box.ymax),b=Math.min(box.xmax,sign===1?box.ymax:-box.ymin);if(a>=b)continue;pieces=pieces.flatMap(([start,end])=>b<=start||a>=end?[[start,end]]:[[start,Math.max(start,a)],[Math.min(end,b),end]].filter(([x,y])=>y-x>1e-8));}const number=n=>Number(n.toFixed(7)),path=pieces.map(([a,b])=>`M ${number(a)},${number(sign*a)} L ${number(b)},${number(sign*b)}`).join(' ');if(path)shapes.push({type:'path',path,xref:'x',yref:'y',layer:'below',line:{color:'#808080',width:1.1,dash:'solid'},opacity:.48,fillcolor:'rgba(0,0,0,0)',showlegend:false,legendgroup:group,name:sign===1?'Y = X · equal changes':'Y = −X · opposite changes',visible:old.find(s=>s.legendgroup===group)?.visible??true});}
  return shapes;
}

function foldGuideAnnotations(g,shapes,corner){
  const xa=g._fullLayout.xaxis,ya=g._fullLayout.yaxis,xr=corner.update['xaxis.range']||xa.range,yr=corner.update['yaxis.range']||ya.range,w=xa._length,h=ya._length,sx=w/(xr[1]-xr[0]),sy=h/(yr[1]-yr[0]),p=g.__braLastAppearance||{},size=Math.min(12,Number(p.fontSize)||13,Math.max(9,h/30)),family=p.fontFamily||'Segoe UI',ctx=document.createElement('canvas').getContext('2d'),points=[],occupied=[],result=[];
  const overlaps=(a,b)=>a.left<b.right&&a.right>b.left&&a.top<b.bottom&&a.bottom>b.top;
  ctx.font=`${p.italic?'italic ':''}${p.bold?'700 ':''}${size}px ${family}`;
  for(const q of FC_QUADRANTS){const left=q.x>0?w-10-corner.boxWidth:10,top=q.y>0?10:h-10-corner.boxHeight;occupied.push({left:left-6,right:left+corner.boxWidth+6,top:top-6,bottom:top+corner.boxHeight+6});}
  (g.data||[]).forEach((t,i)=>{if(t.visible===false||t.visible==='legendonly'||isSelectionOverlay(t)||!t.customdata?.length)return;const d=g._fullData?.[i]||t;for(let j=0;j<(d.x?.length||0);j++){const x=Number(d.x[j]),y=Number(d.y?.[j]);if(d.x[j]!=null&&d.y?.[j]!=null&&Number.isFinite(x)&&Number.isFinite(y))points.push({left:(x-xr[0])*sx-12,right:(x-xr[0])*sx+12,top:(yr[1]-y)*sy-12,bottom:(yr[1]-y)*sy+12});}});
  for(const shape of shapes.filter(s=>String(s.legendgroup||'').startsWith('BRA_FC_GUIDE_'))){
    const equal=shape.legendgroup.endsWith('EQUAL'),sign=equal?1:-1,text=equal?'y = x':'y = −x',angle=-sign*Math.atan2(sy,sx),tw=ctx.measureText(text).width+8,th=size*1.5+8,bw=Math.abs(Math.cos(angle))*tw+Math.abs(Math.sin(angle))*th,bh=Math.abs(Math.sin(angle))*tw+Math.abs(Math.cos(angle))*th,offset=size*.5+6,xshift=-Math.sin(angle)*offset,yshift=-Math.cos(angle)*offset;
    const segments=[...shape.path.matchAll(/M ([-\d.]+),([-\d.]+) L ([-\d.]+),([-\d.]+)/g)].flatMap(m=>{const a=Number(m[1]),b=Number(m[3]);return equal?[[Math.max(0,a),b]]:[[a,Math.min(0,b)]];}).filter(([a,b])=>b>a).sort((a,b)=>(b[1]-b[0])-(a[1]-a[0]));
    let chosen=null;
    for(const [a,b] of segments){for(const fraction of [.97,.93,.89,.85,.81,.77,.73,.69,.65,.6,.55,.5,.45,.4]){for(const [dx,dy] of [[xshift,yshift]]){const x=equal?a+(b-a)*fraction:b-(b-a)*fraction,y=sign*x,cx=(x-xr[0])*sx+dx,cy=(yr[1]-y)*sy-dy,box={left:cx-bw/2-4,right:cx+bw/2+4,top:cy-bh/2-4,bottom:cy+bh/2+4};if(box.left<4||box.right>w-4||box.top<4||box.bottom>h-4||occupied.some(q=>overlaps(box,q))||points.some(q=>overlaps(box,q)))continue;chosen={x,y,box,xshift:dx,yshift:dy};break;}if(chosen)break;}if(chosen)break;}
    if(!chosen)continue;occupied.push(chosen.box);
    result.push({name:'BRA_FC_GUIDE_LABEL_'+(equal?'EQUAL':'OPPOSITE'),text,x:chosen.x,y:chosen.y,xshift:chosen.xshift,yshift:chosen.yshift,xref:'x',yref:'y',xanchor:'center',yanchor:'middle',textangle:angle*180/Math.PI,showarrow:false,font:{size,family,color:shape.line.color},bgcolor:'#ffffff',borderpad:2,visible:shape.visible!==false&&shape.visible!=='legendonly'});
  }
  return result;
}

function foldCornerLayout(g){
  const p=g.__braLastAppearance||{},xa=g._fullLayout?.xaxis,ya=g._fullLayout?.yaxis,width=Math.max(1,Number(xa?._length)||1),height=Math.max(1,Number(ya?._length)||1),requested=Math.max(8,Number(p.fontSize)||13),family=p.fontFamily||'Segoe UI',canvas=document.createElement('canvas'),ctx=canvas.getContext('2d'),style=`${p.italic?'italic ':''}${p.bold?'700 ':''}`;
  ctx.font=`${style}${requested}px ${family}`;const longest=ctx.measureText('Y-axis: downregulated').width,font=Math.max(8,Math.min(requested,requested*Math.max(30,width*.44-20)/Math.max(1,longest),Math.max(8,(height*.28-20)/3.9))),estimatedWidth=longest*font/requested+14,estimatedHeight=font*3.9+14,active=[];
  const styleKey=JSON.stringify([font,family,p.bold,p.italic]);if(g.__braCornerObservedStyle!==styleKey){g.__braCornerObservedStyle=styleKey;g.__braCornerObserved={width:0,height:0};}const observed=g.__braCornerObserved,rect=g.getBoundingClientRect(),sx=rect.width/Math.max(1,g._fullLayout.width),sy=rect.height/Math.max(1,g._fullLayout.height);(g.layout.annotations||[]).forEach((a,i)=>{if(!String(a.name||'').startsWith('BRA_FC_QUADRANT_')||Math.abs(Number(a.font?.size)-font)>.25)return;const box=g.querySelector('.annotation[data-index="'+i+'"]')?.getBoundingClientRect();if(box){observed.width=Math.max(observed.width,box.width/Math.max(.01,sx));observed.height=Math.max(observed.height,box.height/Math.max(.01,sy));}});const boxWidth=Math.max(estimatedWidth,observed.width+6),boxHeight=Math.max(estimatedHeight,observed.height+6);
  (g.data||[]).forEach((trace,index)=>{if(trace.visible!==false&&trace.visible!=='legendonly'&&!isSelectionOverlay(trace)&&trace.customdata?.length)active.push(index);});
  const key=JSON.stringify([g.layout.datarevision,active,Math.round(width),Math.round(height),font,family,p.bold,p.italic,Math.round(boxWidth),Math.round(boxHeight)]),update={};
  if(g.__braFoldCornerFit!==key||xa.autorange===true||ya.autorange===true){
    // Only pad the initial/reset view; normal panning and zooming remain intact.
    g.__braFoldCornerFit=key;const points=[];let extent=1;
    for(const index of active){const trace=g._fullData?.[index]||g.data[index];for(let i=0;i<(trace.x?.length||0);i++){const x=trace.x[i],y=trace.y?.[i];if(x==null||y==null||!Number.isFinite(Number(x))||!Number.isFinite(Number(y)))continue;points.push([Math.abs(Number(x)),Math.abs(Number(y))]);extent=Math.max(extent,Math.abs(Number(x)),Math.abs(Number(y)));}}
    extent*=1.08;const xClear=Math.max(.02,1-2*(boxWidth+24)/width),yClear=Math.max(.02,1-2*(boxHeight+24)/height);for(const [x,y]of points)extent=Math.max(extent,Math.min(x/xClear,y/yClear)*1.035);
    extent*=g.__braFoldGuidePad||1;
    if(points.length)Object.assign(update,{'xaxis.range':[-extent,extent],'yaxis.range':[-extent,extent],'xaxis.autorange':false,'yaxis.autorange':false});
  }
  return {font,boxWidth,boxHeight,update};
}

async function refreshDERegions(g){
  const venn=g?.layout?.meta?.bra_kind==='de_venn',fold=foldComparisonPlot(g);if(!venn&&!fold)return;
  const corner=fold?foldCornerLayout(g):null;
  const selected=g.__braRegionSelection,oldAnnotations=g.layout.annotations||[],oldShapes=g.layout.shapes||[],annotations=oldAnnotations.filter(a=>!String(a.name||'').startsWith('BRA_FC_QUADRANT_')&&!String(a.name||'').startsWith('BRA_FC_GUIDE_LABEL_')),shapes=oldShapes.filter(s=>s.name!=='BRA_SELECTION_INFO_DE_REGION');
  if(fold){const groups=foldQuadrantMembers(g),font=corner.font;for(const group of groups.values()){const active=selected?.quadrant===group.id;annotations.push({name:'BRA_FC_QUADRANT_'+group.id,text:'<b>'+group.genes.size.toLocaleString('en-US')+' genes</b><br>Y-axis: '+(group.y>0?'upregulated':'downregulated')+'<br>X-axis: '+(group.x>0?'upregulated':'downregulated'),xref:'paper',yref:'paper',x:group.x>0?1:0,y:group.y>0?1:0,xshift:group.x>0?-10:10,yshift:group.y>0?-10:10,xanchor:group.x>0?'right':'left',yanchor:group.y>0?'top':'bottom',align:group.x>0?'right':'left',showarrow:false,captureevents:true,font:{size:font,color:active?'#183b33':'#435b52'},bgcolor:active?'#d9ece5':'#ffffff',bordercolor:active?'#2f8f83':'rgba(0,0,0,0)',borderwidth:active?1.5:0,borderpad:5});}
    const group=groups.get(selected?.quadrant),xr=g._fullLayout?.xaxis?.range,yr=g._fullLayout?.yaxis?.range;if(group&&xr&&yr){const xmin=Math.min(...xr),xmax=Math.max(...xr),ymin=Math.min(...yr),ymax=Math.max(...yr),x0=group.x>0?Math.max(0,xmin):xmin,x1=group.x>0?xmax:Math.min(0,xmax),y0=group.y>0?Math.max(0,ymin):ymin,y1=group.y>0?ymax:Math.min(0,ymax);if(x1>x0&&y1>y0)shapes.push({name:'BRA_SELECTION_INFO_DE_REGION',type:'rect',xref:'x',yref:'y',x0,x1,y0,y1,layer:'below',line:{width:0},fillcolor:'#2f8f83',opacity:.12});}
  }else if(selected?.venn){const circles=vennRegionCircles(g),bits=selected.venn.slice(5).split('_').map(v=>v==='1'),path=bits.length===circles.length?vennRegionPath(circles,bits):'';if(path)shapes.push({name:'BRA_SELECTION_INFO_DE_REGION',type:'path',path,xref:'x',yref:'y',layer:'below',line:{width:0},fillcolor:vennRegionColor(circles,bits),opacity:.66});}
  if(fold){const guides=foldGuideShapes(g,shapes,corner);shapes.splice(0,shapes.length,...guides);const labels=foldGuideAnnotations(g,guides,corner);if(labels.length<guides.filter(s=>String(s.legendgroup||'').startsWith('BRA_FC_GUIDE_')).length&&Object.keys(corner.update).length&&(g.__braFoldGuidePad||1)<1.5){g.__braFoldGuidePad=Math.min(1.5,(g.__braFoldGuidePad||1)*1.15);g.__braFoldCornerFit=null;return refreshDERegions(g);}annotations.push(...labels);}
  const update={...(corner?.update||{})};if(JSON.stringify(annotations)!==JSON.stringify(oldAnnotations))update.annotations=annotations;if(JSON.stringify(shapes)!==JSON.stringify(oldShapes))update.shapes=shapes;if(Object.keys(update).length)await Plotly.relayout(g,update);
}
function scheduleDERegions(g){clearTimeout(g.__braRegionTimer);g.__braRegionTimer=setTimeout(()=>refreshDERegions(g).catch(()=>{}),45);}
function selectFoldQuadrant(g,id){const group=foldQuadrantMembers(g).get(id);if(!group)return;g.__braLastDataClickAt=Date.now();selectPlotPayload(g,{type:'bra-specialized-selection',term_id:'fc_quadrant_'+id,label:group.label+' · '+group.genes.size+' genes',genes:[...group.genes],quadrant:id,region_selection:true});}
function foldPointAt(g,press){let nearest=null,distance=Infinity;const xa=g._fullLayout.xaxis,ya=g._fullLayout.yaxis;(g.data||[]).forEach((trace,ti)=>{if(trace.visible===false||trace.visible==='legendonly'||isSelectionOverlay(trace))return;const computed=g._fullData?.[ti]||trace;for(let i=0;i<(trace.customdata?.length||0);i++){if(!pointGenes(trace.customdata[i]).length)continue;const x=computed.x?.[i],y=computed.y?.[i];if(x==null||y==null)continue;const dx=xa.d2p(x)-press.px,dy=ya.d2p(y)-press.py,d=Math.hypot(dx,dy),size=Number(markerValueAt(trace.marker?.size,i))||6;if(d<=Math.max(5,size/2+2)&&d<distance){nearest={custom:trace.customdata[i],point:{curveNumber:ti,pointNumber:i}};distance=d;}}});return nearest;}
function bindDERegionClicks(g){
  if(g.__braRegionClickBound||g.layout?.meta?.bra_kind!=='de_venn'&&!foldComparisonPlot(g))return;g.__braRegionClickBound=true;let press=null,legendPress=null;
  g.addEventListener('pointerdown',event=>{if(event.button!==0)return;if(event.target?.closest?.('.legend')){legendPress={x:event.clientX,y:event.clientY};return;}if(event.target?.closest?.('.modebar,.annotation,g.colorbar'))return;const bounds=g.getBoundingClientRect(),xaxis=g._fullLayout?.xaxis,yaxis=g._fullLayout?.yaxis,x=event.clientX-bounds.left-xaxis?._offset,y=event.clientY-bounds.top-yaxis?._offset;if(!(x>=0&&x<=xaxis?._length&&y>=0&&y<=yaxis?._length))return;press={x:event.clientX,y:event.clientY,px:x,py:y,dx:xaxis.p2d(x),dy:yaxis.p2d(y),moved:false};},true);
  window.addEventListener('pointermove',event=>{if(legendPress&&Math.hypot(event.clientX-legendPress.x,event.clientY-legendPress.y)>5)g.__braFoldLegendMoved=true;if(press&&Math.hypot(event.clientX-press.x,event.clientY-press.y)>5)press.moved=true;},true);
  // Plotly can emit a stale pinned hover point on an empty-area click. Resolve
  // physical clicks from their coordinates before its synthetic click fires.
  window.addEventListener('pointerup',()=>{const current=press;press=null;legendPress=null;if(!current||current.moved)return;g.__braRegionClickHandledUntil=Date.now()+180;if(foldComparisonPlot(g)){const point=foldPointAt(g,current);if(point){g.__braLastDataClickAt=Date.now();selectPlotPayload(g,parseSelection(point.custom),point.point);}else if(current.dx&&current.dy)selectFoldQuadrant(g,(current.dx>0?'up':'down')+'_'+(current.dy>0?'up':'down'));}else{const bits=vennRegionCircles(g).map(c=>Math.hypot(current.dx-c.x,current.dy-c.y)<c.r);if(!bits.some(Boolean))return;const region=vennRegionData(g,'venn_'+bits.map(v=>v?'1':'0').join('_'));if(region){g.__braLastDataClickAt=Date.now();selectPlotPayload(g,{...parseSelection(region.custom),region_selection:true},region.point);}}},true);
  window.addEventListener('pointercancel',()=>{press=null;legendPress=null;},true);scheduleDERegions(g);
}

function selectPlotPayload(g,payload,point=null){
  if(String(g.layout?.meta?.bra_kind||'').startsWith('gsea_'))return focusGsea(g,{terms:[payload.term_id],genes:payload.focus_gene?[payload.focus_gene]:[],payload});
  const revision=Number(g.__braSelectionRevision||0)+1;g.__braSelectionRevision=revision;g.__braHasSelection=false;cancelSelectionHover(g);
  const work=async()=>{
    if(revision!==Number(g.__braSelectionRevision||0))return;
    const replaceChord=String(g.layout?.meta?.bra_kind||'')==='enrichment_gene_term_chord'&&Number.isInteger(point?.curveNumber)&&Number.isInteger(point?.pointNumber);
    await clearSelectionVisuals(g,{preserveRevision:true,replaceChord});if(revision!==Number(g.__braSelectionRevision||0))return;
    g.__braHasSelection=true;g.__braSelectedGenes=normalizedGenes(payload.genes?.length?payload.genes:[payload.term_id]);
    if(g.layout?.meta?.bra_kind==='de_venn'&&/^venn_[01]_[01](?:_[01])?$/.test(payload.term_id||''))g.__braRegionSelection={venn:payload.term_id};
    if(foldComparisonPlot(g)&&payload.quadrant){const group=foldQuadrantMembers(g).get(payload.quadrant);if(group){g.__braRegionSelection={quadrant:group.id};await applyExclusiveSelection(g,group.byTrace);}}
    await refreshDERegions(g);
    const curveNumber=Number(point?.curveNumber),pointNumber=Number(point?.pointNumber),trace=g.data?.[curveNumber],isBar=String(trace?.type||'')==='bar',kind=String(g?.layout?.meta?.bra_kind||''),isRanked=rankedSelectionPlot(g),isMA=kind==='de_ma';
    if(Number.isInteger(curveNumber)&&Number.isInteger(pointNumber)){const match={curveNumber,pointNumber},byTrace=new Map([[curveNumber,[pointNumber]]]);await applyExclusiveSelection(g,byTrace);await applyPiePullSelection(g,byTrace);if(isBar)emphasizeBarCategory(g,curveNumber,pointNumber);if(isRanked)await emphasizeRankedGene(g,match,g.__braSelectedGenes[0]||payload.term_id);else if(isMA){g.__braPrimarySelection={match,gene:g.__braSelectedGenes[0]||payload.term_id};await pointOverlay(g,match);await refreshPersistentSelection(g);}else if(!isBar&&String(trace?.type||'').toLowerCase()!=='pie'){g.__braPrimarySelection={match,gene:g.__braSelectedGenes[0]||payload.term_id,payload};await refreshPersistentSelection(g);}}
    if(revision!==Number(g.__braSelectionRevision||0))return;send(payload);cancelSelectionHover(g);
  };
  g.__braSelectionWork=Promise.resolve(g.__braSelectionWork).catch(()=>{}).then(work);
}
function graphIsDisplayed(g){return Boolean(g?.isConnected&&g?._fullLayout&&g.getClientRects?.().length);}
function safeResize(g){if(!graphIsDisplayed(g))return Promise.resolve();try{return Promise.resolve(Plotly.Plots.resize(g)).catch(()=>{});}catch(_err){return Promise.resolve();}}
function wrapAxisLabel(value,width,maxLines=4){const text=String(value??'').replace(/<br\s*\/?>/gi,' ').replace(/\s+/g,' ').trim();if(!text||text.length<=width)return text;const words=text.split(' '),lines=[];let line='';for(const word of words){const next=line?line+' '+word:word;if(!line||next.length<=width)line=next;else{lines.push(line);line=word;if(lines.length>=maxLines-1)break;}}if(line&&lines.length<maxLines)lines.push(line);const used=lines.join(' ');if(used.length<text.length&&lines.length)lines[lines.length-1]=lines[lines.length-1].replace(/[.…]*$/,'')+'…';return lines.join('<br>');}
function titleCaseAxisText(value){
  return String(value??'').split(/(<[^>]*>|&(?:#\d+|#x[0-9a-f]+|[a-z][a-z0-9]*);)/gi).map(part=>part.startsWith('<')||part.startsWith('&')&&part.endsWith(';')?part:part.replace(/[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)*(?:[₀-₉²³⁰¹⁴-⁹]+)?(?:-[A-Za-z]+)*/g,word=>{
    if(/^log(?:[0-9₀-₉].*|CPM|FC)?$/i.test(word))return word.replace(/^log/i,'log');
    if(/^ln$/i.test(word))return 'ln';
    if(/^(?:p|q|padj|p-value|q-value|pH|z|z-score|t|t-test|r|r²|rho|tau|limma|bp|kb|mb|nt|aa|s|ms|min|h|mg|g|kg|ml|nm|mm|cm|km|m|l|mol|mmol)$/i.test(word)||/[A-Z]/.test(word.slice(1))||/[0-9_.]/.test(word))return word;
    return word.split('-').map(piece=>piece.charAt(0).toUpperCase()+piece.slice(1)).join('-');
  })).join('');
}
function titleCasePlotLabels(layout,data=[]){
  if(data.some(trace=>trace.type==='heatmap'))for(const key of ['xaxis','yaxis'])if(layout[key])layout[key].title={text:''};
  const title=object=>{if(!object?.title)return;if(typeof object.title==='string')object.title=titleCaseAxisText(object.title);else if(object.title.text!=null)object.title={...object.title,text:titleCaseAxisText(object.title.text)};};
  for(const [key,value] of Object.entries(layout||{})){if(/^[xyz]axis\d*$/.test(key))title(value);else if(/^scene\d*$/.test(key))for(const axis of ['xaxis','yaxis','zaxis'])title(value?.[axis]);else if(/^coloraxis\d*$/.test(key))title(value?.colorbar);}
  for(const trace of data){title(trace?.colorbar);title(trace?.marker?.colorbar);}
}

async function applyNativeAxisTitleCase(g){
  if(!g?.layout||g.__braAxisTitleCaseBusy)return;const patch={},traces=[];
  const heat=(g.data||[]).some(trace=>trace.type==='heatmap'),add=(object,path)=>{const value=typeof object?.title==='string'?object.title:object?.title?.text,next=heat&&['xaxis','yaxis'].includes(path)?'':titleCaseAxisText(value);if(value!=null&&next!==value)patch[path+'.title.text']=next;};
  for(const [key,value] of Object.entries(g.layout)){if(/^[xyz]axis\d*$/.test(key))add(value,key);else if(/^scene\d*$/.test(key))for(const axis of ['xaxis','yaxis','zaxis'])add(value?.[axis],key+'.'+axis);else if(/^coloraxis\d*$/.test(key))add(value?.colorbar,key+'.colorbar');}
  (g.data||[]).forEach((trace,index)=>{const attributes={};for(const path of ['colorbar','marker.colorbar']){const bar=path==='colorbar'?trace.colorbar:trace.marker?.colorbar,value=typeof bar?.title==='string'?bar.title:bar?.title?.text;if(value!=null&&titleCaseAxisText(value)!==value)attributes[path+'.title.text']=titleCaseAxisText(value);}if(Object.keys(attributes).length)traces.push([index,attributes]);});
  if(!Object.keys(patch).length&&!traces.length)return;g.__braAxisTitleCaseBusy=true;
  try{if(Object.keys(patch).length)await Plotly.relayout(g,patch);for(const [index,attributes] of traces)await Plotly.restyle(g,attributes,[index]);}finally{g.__braAxisTitleCaseBusy=false;}
}
function scheduleNativeAxisTitleCase(g){clearTimeout(g.__braAxisTitleCaseTimer);g.__braAxisTitleCaseTimer=setTimeout(()=>applyNativeAxisTitleCase(g).catch(()=>{}),20);}

function specializedAxisTitleDefaults(g){
  if(g?.__braAxisTitleDefaults)return g.__braAxisTitleDefaults;
  const title=axis=>titleCaseAxisText(String(typeof axis?.title==='string'?axis.title:(axis?.title?.text||''))),firstTitle=(...axes)=>axes.map(title).find(value=>value.trim())||'',layout=g?.layout||{},full=g?._fullLayout||{},layoutScene=layout.scene||{},fullScene=full.scene||{};
  const defaults={x:firstTitle(layoutScene.xaxis,fullScene.xaxis,layout.xaxis,full.xaxis),y:firstTitle(layoutScene.yaxis,fullScene.yaxis,layout.yaxis,full.yaxis),z:firstTitle(layoutScene.zaxis,fullScene.zaxis),y2:layout.meta?.bra_kind==='gsea_nes_significance'?firstTitle(layout.yaxis2,full.yaxis2):''};if(g)g.__braAxisTitleDefaults=defaults;return defaults;
}
function applyLFCDisplay(g,mode){
  const kind=String(g?.layout?.meta?.bra_kind||'');if(!['de_ma','de_gene_rank'].includes(kind))return Promise.resolve();
  const shrunken=mode==='shrunken',updates=[],changed=g.__braLFCDisplay!==(shrunken?'shrunken':'original');g.__braLFCDisplay=shrunken?'shrunken':'original';if(!changed)return Promise.resolve();
  (g.data||[]).forEach((trace,index)=>{if(isSelectionOverlay(trace))return;const meta=traceMeta(trace),values=shrunken?meta.bra_lfc_shrunken:meta.bra_lfc_original;if(!Array.isArray(values))return;const update=kind==='de_ma'?{y:[values]}:{'marker.color':[values],'marker.colorbar.title.text':'log₂ FC ('+g.__braLFCDisplay+')'};updates.push(Promise.resolve(Plotly.restyle(g,update,[index])));});
  if(kind==='de_ma'&&updates.length&&changed)updates.push(Promise.resolve(Plotly.relayout(g,{'yaxis.title.text':'log₂ fold change ('+g.__braLFCDisplay+')','yaxis.autorange':true})));
  return Promise.all(updates).then(()=>{if(g.__braPrimarySelection)return refreshPersistentSelection(g);}).catch(()=>{});
}
function applyVennColors(g,p,queueRelayout,queueRestyle){
  if(g?.layout?.meta?.bra_kind!=='de_venn')return;
  const fallback=g.layout.meta.bra_venn_colors||['#2f8f83','#d1775b','#5f83bd'],colors=Array.isArray(p.vennSetColors)?p.vennSetColors:fallback,update={};
  (g.layout.shapes||[]).forEach((shape,index)=>{if(!String(shape.name||'').startsWith('BRA_VENN_SET_'))return;const color=/^#[0-9a-f]{6}$/i.test(String(colors[index]||''))?colors[index]:fallback[index];update[`shapes[${index}].fillcolor`]=color;update[`shapes[${index}].line.color`]=color;const trace=(g.data||[]).findIndex(t=>t.meta?.bra_venn_set===index);if(trace>=0)queueRestyle(g,{'marker.color':color},[trace]);});
  if(Object.keys(update).length)queueRelayout(g,update);
}

async function applyAppearance(g,p){
  if(typeof g.layout.title==='string')g.layout.title={text:g.layout.title};for(const key of Object.keys(g.layout))if(/^[xy]axis\d*$/.test(key)&&typeof g.layout[key]?.title==='string')g.layout[key].title={text:g.layout[key].title};
  if(g.__braGseaChanging){g.__braPendingAppearance=p;return;}
  if(g?.layout?.meta?.bra_kind==='gsea_multi')p={...p,useCustomColors:false};
  if(['enrichment_circos','enrichment_gene_term_chord'].includes(String(g?.layout?.meta?.bra_kind||'')))p={...p,useCustomColors:false,specializedColorScale:'Viridis',enrichmentCircosColors:{},geneTermChordColors:{}};
  g.__braLastAppearance={...p};window.__braLastAppearance={...p};
  const previouslyShowing=window.__braShowSelectionInfo!==false;window.__braShowSelectionInfo=p.showSelectionInfo!==false;if(!window.__braShowSelectionInfo)clearTransientInfo(g);
  window.__braShowPlotLabels=p.showLabels!==false;
  const family=String(p.fontFamily||'Segoe UI'),size=Math.max(6,Math.min(72,Number(p.fontSize)||13)),color=/^#[0-9a-f]{6}$/i.test(String(p.fontColor||''))?p.fontColor:'#1e2a22',weight=p.bold?'700':'400',style=p.italic?'italic':'normal',decoration=p.underline?'underline':'none';
  let css=document.getElementById('braAppliedTypography');if(!css){css=document.createElement('style');css.id='braAppliedTypography';document.head.appendChild(css);}
  document.documentElement.style.setProperty('--bra-plot-font-family',family);document.documentElement.style.setProperty('--bra-plot-font-size',size+'px');document.documentElement.style.setProperty('--bra-plot-font-weight',weight);document.documentElement.style.setProperty('--bra-plot-font-style',style);document.documentElement.style.setProperty('--bra-plot-font-decoration',decoration);
  css.textContent='.js-plotly-plot text,.hoverlayer text{font-family:var(--bra-plot-font-family)!important;font-size:var(--bra-plot-font-size)!important;font-weight:var(--bra-plot-font-weight)!important;font-style:var(--bra-plot-font-style)!important;text-decoration:var(--bra-plot-font-decoration)!important;fill:'+color+'!important;}.js-plotly-plot.bra-multi-comparison .xaxislayer-above .xtick text{font-size:var(--bra-multi-comparison-font-size,11px)!important;}.js-plotly-plot.bra-dot-layout .colorbar text,.js-plotly-plot.bra-dot-layout .textpoint text,.js-plotly-plot.bra-dot-layout .bra-size-key-title text{font-size:min(var(--bra-plot-font-size,12px),12px)!important;}.js-plotly-plot.bra-fit-heatmap-labels .yaxislayer-above .ytick text{font-size:var(--bra-heatmap-y-size)!important;}.js-plotly-plot.bra-fit-heatmap-labels .xaxislayer-above .xtick text{font-size:var(--bra-heatmap-x-size)!important;}.js-plotly-plot.bra-fit-heatmap-labels .colorbar text{font-size:min(var(--bra-plot-font-size,13px),13px)!important;}.js-plotly-plot.bra-fit-category-labels .yaxislayer-above .ytick text{font-size:var(--bra-fit-category-font-size)!important;}.js-plotly-plot .bra-module-group text{font-size:var(--bra-fit-module-group-font-size)!important;}.js-plotly-plot.bra-fit-module-matrix .xaxislayer-above .xtick text{font-size:var(--bra-fit-module-axis-font-size)!important;}.js-plotly-plot .bra-module-note text{font-size:var(--bra-fit-module-font-size)!important;}.js-plotly-plot .bra-selection-info-annotation text{font-size:min(var(--bra-plot-font-size),12px)!important;}.js-plotly-plot .bra-single-gene-statistic text{font-size:min(var(--bra-plot-font-size),var(--bra-stat-font-size,12px))!important;}.js-plotly-plot.bra-tight-fold-legend .legend text{font-size:16px!important;}.js-plotly-plot .bra-fc-guide-label text{font-size:var(--bra-guide-font-size,12px)!important;}.js-plotly-plot .bra-fc-corner text{font-size:var(--bra-corner-font-size,13px)!important;}.js-plotly-plot .bra-chord-label text{font-size:min(var(--bra-plot-font-size),8px)!important;}.js-plotly-plot .bra-circos-key-label text{font-size:var(--bra-circos-term-font-size,10px)!important;font-weight:400!important;}.js-plotly-plot .bra-circos-track-label text{font-size:8px!important;font-weight:400!important;}';
  const background=/^#[0-9a-f]{6}$/i.test(String(p.backgroundColor||''))?p.backgroundColor:'#ffffff',font={family,size,color},update={'font.family':family,'font.size':size,'font.color':color,'title.text':String(p.plotTitle||''),'title.x':0,'title.xanchor':'left','title.y':.995,'title.yanchor':'top','paper_bgcolor':background,'plot_bgcolor':background};
  const axisState=window.__braSpecializedAxisTitleState||(window.__braSpecializedAxisTitleState={...specializedAxisTitleDefaults(g)}),showAxisTitles=p.showAxisTitles!==false,isCircos=['enrichment_circos','enrichment_gene_term_chord'].includes(String(g?.layout?.meta?.bra_kind||''));
  const requestedX=p.hasAxisTitleOverride===true?String(p.xAxisTitle??''):axisState.x,requestedY=p.hasAxisTitleOverride===true?String(p.yAxisTitle??''):axisState.y,requestedZ=p.hasAxisTitleOverride===true?String(p.zAxisTitle??''):axisState.z,kind=String(g?.layout?.meta?.bra_kind||''),networkKind=['network','coexpression_network','gene_term_network','enrichment_network'].includes(kind);if(!isCircos){if(g.layout?.scene){update['scene.xaxis.title.text']=showAxisTitles?requestedX:'';update['scene.yaxis.title.text']=showAxisTitles?requestedY:'';update['scene.zaxis.title.text']=showAxisTitles?requestedZ:'';}else{if(g.layout?.xaxis)update['xaxis.title.text']=networkKind?'':(showAxisTitles?requestedX:'');if(g.layout?.yaxis)update['yaxis.title.text']=networkKind?'':(showAxisTitles?requestedY:'');}if(networkKind){update['xaxis.visible']=false;update['xaxis.showticklabels']=false;update['xaxis.showgrid']=false;update['xaxis.zeroline']=false;update['yaxis.visible']=false;update['yaxis.showticklabels']=false;update['yaxis.showgrid']=false;update['yaxis.zeroline']=false;}}
  if(kind==='gsea_nes_significance'){update['yaxis2.title.text']=showAxisTitles?String(p.hasAxisTitleOverride?p.y2AxisTitle??axisState.y2:axisState.y2):'';update.showlegend=p.showLegend!==false;if(p.legendPosition&&Number.isFinite(p.legendPosition.x)&&Number.isFinite(p.legendPosition.y)){update['legend.x']=p.legendPosition.x;update['legend.y']=p.legendPosition.y;}}
  if(p.hasAxisTitleOverride!==true&&showAxisTitles&&kind!=='gsea_nes_significance'){delete update['scene.xaxis.title.text'];delete update['scene.yaxis.title.text'];delete update['scene.zaxis.title.text'];if(!networkKind){delete update['xaxis.title.text'];delete update['yaxis.title.text'];}}
  if(kind==='gsea_profile'){if(!g.__braGseaNativeTitle)g.__braGseaNativeTitle=String(g.layout?.title?.text||'');update['title.text']=String(p.plotTitle||g.__braGseaNativeTitle);}
  const showGridlines=p.showGridlines===true&&!['enrichment_circos','enrichment_gene_term_chord','network','coexpression_network','gene_term_network','enrichment_network','go_landscape','go_semantic_similarity','module_trait','module_expression_heatmap','go_cellular_component'].includes(kind);
  for(const key of Object.keys(g.layout||{})){if(/^xaxis\d*$|^yaxis\d*$/.test(key)){update[key+'.tickfont']=font;update[key+'.title.font']=font;update[key+'.showgrid']=showGridlines;}}
  if(g.layout?.polar){update['polar.radialaxis.showgrid']=showGridlines;update['polar.angularaxis.showgrid']=showGridlines;}
  if(g.layout?.legend)update['legend.font']=font;
  const legendDefault=g.__braLegendDefaults||(g.__braLegendDefaults={orientation:g.layout.legend?.orientation||'v',x:g.layout.legend?.x??1,y:g.layout.legend?.y??1,xanchor:g.layout.legend?.xanchor||'left',yanchor:g.layout.legend?.yanchor||'top'});
  if(['h','v'].includes(p.legendOrientation)){update['legend.orientation']=p.legendOrientation;update['legend.x']=p.legendPosition?.x??(p.legendOrientation==='h'?0:1);update['legend.y']=p.legendPosition?.y??1.03;update['legend.xanchor']=p.legendOrientation==='h'?'left':'right';update['legend.yanchor']='bottom';}else{update['legend.orientation']=legendDefault.orientation;update['legend.x']=p.legendPosition?.x??legendDefault.x;update['legend.y']=p.legendPosition?.y??legendDefault.y;update['legend.xanchor']=legendDefault.xanchor;update['legend.yanchor']=legendDefault.yanchor;}
  const annotations=Array.isArray(g.layout?.annotations)?g.layout.annotations:[];annotations.forEach((annotation,i)=>{const name=String(annotation?.name||''),annotationSize=Number(annotation?.font?.size),bounded=(name.startsWith('BRA_SELECTION_INFO')||name.startsWith('BRA_FC_GUIDE_LABEL_'))?12:name.startsWith('BRA_CIRCOS_TRACK_')?10:(name.startsWith('BRA_CIRCOS_TERM_')||name.startsWith('BRA_CIRCOS_KEY_'))?11:(name.startsWith('BRA_CHORD_TERM_LABEL::')||name.startsWith('BRA_CHORD_GENE_LABEL::'))?8:null;update[`annotations[${i}].font`]=bounded===null?font:{family,size:Math.min(size,Number.isFinite(annotationSize)?annotationSize:bounded,bounded),color};});
  const spacing=window.__braSpecializedAxisSpacingState||(window.__braSpecializedAxisSpacingState={left:Number(g.layout?.margin?.l??g._fullLayout?.margin?.l??70),bottom:Number(g.layout?.margin?.b??g._fullLayout?.margin?.b??58),right:Number(g.layout?.margin?.r??g._fullLayout?.margin?.r??28),top:Number(g.layout?.margin?.t??g._fullLayout?.margin?.t??28),yTickText:{}}),requestedLeft=Number(p.axisLeftSpace)||0,requestedBottom=Number(p.axisBottomSpace)||0,requestedRight=Number(p.axisRightSpace)||0,requestedTop=Number(p.axisTopSpace)||0;if(!spacing.yTickText)spacing.yTickText={};
  update['margin.l']=requestedLeft>0?requestedLeft:spacing.left;
  update['margin.b']=requestedBottom>0?requestedBottom:spacing.bottom;
  const cbState=colorbarState(g);cbState.userMarginRight=requestedRight;
  update['margin.r']=requestedRight>0?requestedRight:(cbState.movedAway?28:spacing.right);
  update['margin.t']=requestedTop>0?requestedTop:spacing.top;
  if(g?.layout?.meta?.bra_kind==='single_gene_expression'){g.__braSingleGeneBaseRight=Number(update['margin.r']);update['title.text']=g.__braHasSelection?'Single-gene expression · '+g.__braSelectedGenes[0]:'';}
  if(!spacing.autoMargins)spacing.autoMargins={};for(const key of Object.keys(g.layout||{})){if(!/^xaxis\d*$|^yaxis\d*$/.test(key))continue;if(!(key in spacing.autoMargins))spacing.autoMargins[key]=g.layout[key]?.automargin??false;const manual=key.startsWith('y')?requestedLeft>0:requestedBottom>0;update[key+'.automargin']=manual?false:spacing.autoMargins[key];}
  for(const key of Object.keys(g.layout||{})){if(!/^yaxis\d*$/.test(key)||!Array.isArray(g.layout?.[key]?.ticktext))continue;if(!(key in spacing.yTickText))spacing.yTickText[key]=[...g.layout[key].ticktext];const original=spacing.yTickText[key];update[key+'.ticktext']=requestedLeft>0?original.map(value=>wrapAxisLabel(value,Math.max(14,Math.min(76,Math.round(requestedLeft/7.5))),4)):[...original];}
  if(kind==='de_ma'){
    const mode=p.deLfcDisplay==='shrunken'?'shrunken':'original';
    const changed=g.__braLFCDisplay!==mode;
    g.__braLFCDisplay=mode;
    if(showAxisTitles&&!p.hasAxisTitleOverride)update['yaxis.title.text']='log₂ fold change ('+mode+')';
    if(changed)update['yaxis.autorange']=true;
    update.showlegend=p.showLegend!==false;
    const indices=[],values=[],colors=[];
    (g.data||[]).forEach((trace,index)=>{
      if(isSelectionOverlay(trace))return;
      indices.push(index);
      const meta=traceMeta(trace);
      values.push(meta['bra_lfc_'+mode]??trace.y);
      colors.push(trace.name==='Not significant'?p.secondaryColor:p.primaryColor);
    });
    return Plotly.update(g,{y:values,'marker.color':colors},update,indices)
      .then(()=>g.__braPrimarySelection?refreshPersistentSelection(g):undefined)
      .then(()=>safeResize(g));
  }
  const adaptive=functionalFigureSpacing(g,p);if(adaptive.fit){Object.assign(update,adaptive.update);update.height=adaptive.height;g.style.setProperty('height',update.height+'px','important');g.style.flex='1 1 auto';document.documentElement.style.overflow='hidden';document.body.style.overflow='hidden';}if(kind==='multi_contrast_enrichment'){update['xaxis.zeroline']=false;update['yaxis.zeroline']=false;}
  if(update['legend.font']&&Object.prototype.hasOwnProperty.call(update,'legend.font.size')){
    update['legend.font']={...update['legend.font'],size:update['legend.font.size']};
    delete update['legend.font.size'];
  }
  const layoutChanges={},traceChanges=new Map();
  function queueRelayout(_graph,changes){Object.assign(layoutChanges,changes);return Promise.resolve();}
  function queueRestyle(_graph,changes,indices){const targets=indices||g.data.map((_trace,index)=>index);targets.forEach((index,position)=>{const row=traceChanges.get(index)||{};for(const [key,value] of Object.entries(changes))row[key]=Array.isArray(value)?value[position%value.length]:value;traceChanges.set(index,row);});return Promise.resolve();}
  applyVennColors(g,p,queueRelayout,queueRestyle);if(kind==='de_venn')update.showlegend=p.showLegend!==false;
  try{Promise.resolve(queueRelayout(g,update)).then(()=>safeResize(g)).catch(()=>{});}catch(_err){}
  try{queueRestyle(g,{'textfont.family':family,'textfont.size':size,'textfont.color':color});}catch(_err){}
  const showLabels=p.showLabels!==false,state=window.__braSpecializedLabelState||(window.__braSpecializedLabelState={traces:{},axes:{},annotations:{}});
  (g.data||[]).forEach((trace,index)=>{
    if(isSelectionOverlay(trace)||g.layout?.meta?.bra_kind==='de_venn'||traceMeta(trace).bra_role==='size_legend')return;
    if(!state.traces[index])state.traces[index]={mode:trace.mode,textinfo:trace.textinfo,visible:trace.visible};
    const original=state.traces[index],traceUpdate={},role=String(traceMeta(trace).bra_role||'');
    if(role==='chord_label_leaders')traceUpdate.visible=showLabels?(original.visible===undefined?true:original.visible):false;
    if(typeof original.mode==='string'&&original.mode.split('+').includes('text')){
      const parts=original.mode.split('+').filter(part=>part&&part!=='text');
      if(parts.length)traceUpdate.mode=showLabels?original.mode:parts.join('+');
      else traceUpdate.visible=showLabels?(original.visible===undefined?true:original.visible):false;
    }
    if(['pie','sunburst','treemap','funnelarea'].includes(String(trace.type||''))&&original.textinfo!==undefined)traceUpdate.textinfo=showLabels?original.textinfo:'none';
    if(Object.keys(traceUpdate).length)try{queueRestyle(g,traceUpdate,[index]);}catch(_err){}
  });
  const plotAnnotations=Array.isArray(g.layout?.annotations)?g.layout.annotations:[];
  plotAnnotations.forEach((annotation,index)=>{if(g.layout?.meta?.bra_kind==='de_venn')return;const name=String(annotation?.name||''),dataLabel=name==='BRA_RANK_SELECTION'||name.startsWith('BRA_DATA_LABEL')||annotation?.meta?.bra_role==='data_label';if(!dataLabel)return;if(name.startsWith('BRA_SELECTION_INFO')||name==='BRA_SINGLE_GENE_EMPTY'||name.startsWith('BRA_CIRCOS_KEY_')||name.startsWith('BRA_CIRCOS_TERM_'))return;if(!(index in state.annotations))state.annotations[index]=annotation.visible;const visible=name==='BRA_RANK_SELECTION'?showLabels:(showLabels?(state.annotations[index]===undefined?true:state.annotations[index]):false);try{queueRelayout(g,{[`annotations[${index}].visible`]:visible});}catch(_err){}});
  if(kind==='enrichment_circos')scheduleCircosTermLabels(g);
  if(kind==='gsea_multi')updateGseaHeader(g);
  const sampleGroupColors=(p.sampleGroupColors&&typeof p.sampleGroupColors==='object')?p.sampleGroupColors:{},nodeColors=(p.nodeColors&&typeof p.nodeColors==='object')?p.nodeColors:{},moduleNames=(p.moduleNames&&typeof p.moduleNames==='object')?p.moduleNames:{},edgeColor=/^#[0-9a-f]{6}$/i.test(String(p.edgeColor||''))?p.edgeColor:'';
  const moduleDisplay=raw=>String(moduleNames[String(raw)]||'').trim()||String(raw);
  const replaceModuleLabel=(value,raw,display)=>{const source=String(value??''),escaped=String(raw).replace(/[.*+?^${}()|[\]\\]/g,'\\$&'),prefixed=new RegExp('Module\\s+'+escaped+'(?=$|[^A-Za-z0-9_])','g'),token=new RegExp('(^|[^A-Za-z0-9_])'+escaped+'(?=$|[^A-Za-z0-9_])','g');if(prefixed.test(source))return source.replace(prefixed,()=>display);return source.replace(token,(_match,before)=>before+display);};
  const renameModuleData=value=>{if(Array.isArray(value))return value.map(renameModuleData);if(value===null||value===undefined)return value;const raw=String(value);return Object.prototype.hasOwnProperty.call(moduleNames,raw)?moduleDisplay(raw):value;};
  const moduleState=window.__braSpecializedModuleNameState||(window.__braSpecializedModuleNameState={traces:{},annotations:{}}),moduleAxes=Array.isArray(g.layout?.meta?.bra_module_axes)?g.layout.meta.bra_module_axes:[];
  moduleAxes.forEach(spec=>{const axis=String(spec?.axis||''),values=Array.isArray(spec?.values)?spec.values:[],tickvals=Array.isArray(spec?.tickvals)&&spec.tickvals.length===values.length?spec.tickvals:values;if(!axis||!values.length)return;const renamed=values.map(moduleDisplay);try{queueRelayout(g,{[axis+'.tickvals']:tickvals,[axis+'.ticktext']:renamed});}catch(_err){}});
  plotAnnotations.forEach((annotation,index)=>{const match=/^BRA_MODULE::(.*)$/.exec(String(annotation?.name||''));if(!match)return;const raw=match[1],display=moduleDisplay(raw);if(!(index in moduleState.annotations))moduleState.annotations[index]=String(annotation.text||'');const next=replaceModuleLabel(moduleState.annotations[index],raw,display);try{queueRelayout(g,{[`annotations[${index}].text`]:next});}catch(_err){}});
  (g.data||[]).forEach((trace,index)=>{const meta=traceMeta(trace),raw=String(meta.bra_module_raw||'');if(!moduleState.traces[index])moduleState.traces[index]={name:trace.name,text:Array.isArray(trace.text)?[...trace.text]:trace.text,customdata:trace.customdata};const original=moduleState.traces[index],traceUpdate={};if(raw&&String(meta.bra_role||'')!=='node'){const display=moduleDisplay(raw);if(original.name!==undefined)traceUpdate.name=replaceModuleLabel(original.name,raw,display);if(Array.isArray(original.text))traceUpdate.text=[original.text.map(value=>replaceModuleLabel(value,raw,display))];else if(original.text!==undefined)traceUpdate.text=replaceModuleLabel(original.text,raw,display);}/* Plotly.restyle treats a bare outer array as one value per target trace. Double-wrap per-point arrays so customdata/text remain aligned with every point. */if(original.customdata!==undefined&&Object.keys(moduleNames).length)traceUpdate.customdata=[renameModuleData(original.customdata)];if(Object.keys(traceUpdate).length)try{queueRestyle(g,traceUpdate,[index]);}catch(_err){}});

  const preserveCircosSemantic=['enrichment_circos','enrichment_gene_term_chord'].includes(String(g?.layout?.meta?.bra_kind||'')),useCustomColors=p.useCustomColors===true&&!preserveCircosSemantic,primary=/^#[0-9a-f]{6}$/i.test(String(p.primaryColor||''))?p.primaryColor:'#2f8f83',secondary=/^#[0-9a-f]{6}$/i.test(String(p.secondaryColor||''))?p.secondaryColor:'#d1775b',ontologyColors=p.ontologyColors&&typeof p.ontologyColors==='object'?p.ontologyColors:{},palette=String(p.specializedColorScale||'Viridis'),plotStyle=window.__braSpecializedPlotColorState||(window.__braSpecializedPlotColorState={traces:{},coloraxes:{},groupIndices:{}});
  if(!plotStyle.coloraxes)plotStyle.coloraxes={};if(!plotStyle.groupIndices)plotStyle.groupIndices={};
  if(preserveCircosSemantic)(g.data||[]).forEach((trace,index)=>{if(String(traceMeta(trace).bra_role||'')==='significance_track')try{queueRestyle(g,{'marker.colorscale':palette},[index]);}catch(_err){}});
  if(String(g?.layout?.meta?.bra_kind||'')==='enrichment_circos'){
    const requested=p.enrichmentCircosColors&&typeof p.enrichmentCircosColors==='object'?p.enrichmentCircosColors:{},valid=(value,fallback)=>/^#[0-9a-f]{6}$/i.test(String(value||''))?String(value):fallback,colors={richFactor:valid(requested.richFactor,'#6f4b8b'),down:valid(requested.down,'#2f86d3'),up:valid(requested.up,'#d95f52'),geneCount:valid(requested.geneCount,'#d6a33d'),BP:valid(requested.BP,'#f8766d'),MF:valid(requested.MF,'#619cff'),CC:valid(requested.CC,'#00ba38')},ontologyCode=value=>{const code=String(value||'').trim().toUpperCase();if(code==='BP'||code==='BIOLOGICAL PROCESS')return 'BP';if(code==='MF'||code==='MOLECULAR FUNCTION')return 'MF';if(code==='CC'||code==='CELLULAR COMPONENT')return 'CC';return '';};
    (g.data||[]).forEach((trace,index)=>{const meta=traceMeta(trace),role=String(meta.bra_role||''),update={};if(role==='rich_factor_track')update['marker.color']=colors.richFactor;else if(role==='down_track')update['marker.color']=colors.down;else if(role==='up_track')update['marker.color']=colors.up;else if(role==='count_track')update['marker.color']=colors.geneCount;else if(role==='ontology_track'){const categories=Array.isArray(meta.bra_ontology_categories)?meta.bra_ontology_categories:[];if(categories.length)update['marker.color']=[categories.map(value=>colors[ontologyCode(value)]||'#87968d')];}else if(role==='legend_only'){const code=ontologyCode(meta.bra_ontology_category||trace.name);if(code)update['marker.color']=colors[code];}else if(role==='significance_track')update['marker.colorscale']=palette;if(Object.keys(update).length)try{queueRestyle(g,update,[index]);}catch(_err){}});
  }
  if(String(g?.layout?.meta?.bra_kind||'')==='enrichment_gene_term_chord'){
    const requested=p.geneTermChordColors&&typeof p.geneTermChordColors==='object'?p.geneTermChordColors:{},valid=(value,fallback)=>/^#[0-9a-f]{6}$/i.test(String(value||''))?String(value):fallback,termSector=valid(requested.termSector,'#34483c'),paletteName=String(requested.palette||'Plotly'),selection=valid(requested.selection,'#7b2cbf');g.__braChordSelectionColor=selection;
    const active=g.__braChordActiveSelection,selectedTerms=active?.terms||new Set(),selectedGenes=active?.genes||new Set();(g.data||[]).forEach((trace,index)=>{const meta=traceMeta(trace),role=String(meta.bra_role||''),gene=String(meta.bra_gene||''),term=String(meta.bra_term||''),update={};let baseColor='';if(role==='chord_term_sector')baseColor=termSector;else if((role==='chord_gene_sector'||role==='chord_gene_links')&&gene)baseColor=chordGeneColor(gene,paletteName);else if(role==='chord_selection_overlay')baseColor=selection;if(baseColor){const selectedSector=(role==='chord_term_sector'&&selectedTerms.has(term))||(role==='chord_gene_sector'&&selectedGenes.has(gene));update['line.color']=selectedSector?selection:baseColor;try{queueRestyle(g,update,[index]);}catch(_err){}const saved=g.__braChordSelectionVisual;if(saved&&(role==='chord_term_sector'||role==='chord_gene_sector')){if(saved.sectorStyles?.[index])saved.sectorStyles[index].color=baseColor;}else if(saved&&role==='chord_gene_links'&&saved.linkStyles?.[index])saved.linkStyles[index].color=baseColor;}});if(active)styleChordLabelNodes(g,selectedTerms,selectedGenes);
  }
  const markerSequence=value=>Array.isArray(value)?value:(ArrayBuffer.isView(value)?Array.from(value):null);
  (g.data||[]).forEach((trace,index)=>{if(isSelectionOverlay(trace))return;const meta=traceMeta(trace),role=String(meta.bra_role||''),kind=String(g?.layout?.meta?.bra_kind||'');if(kind==='de_venn')return;if(p.foldComparisonColors){const palette=p.foldComparisonColors,valid=value=>/^#[0-9a-f]{6}$/i.test(String(value||'')),categories=Array.isArray(trace.customdata)?trace.customdata.map(row=>row?.[6]):[];if(categories.length&&categories.every(category=>valid(palette[category])))queueRestyle(g,{'marker.color':[categories.map(category=>palette[category])]},[index]);else if(valid(palette[trace.name]))queueRestyle(g,{'marker.color':palette[trace.name]},[index]);return;}if(kind==='gsea_profile'&&role.startsWith('gsea_')){if(role==='gsea_es'||role==='gsea_extremum'){const key=role==='gsea_es'?'line.color':'marker.color',original=plotStyle.traces[index]||(plotStyle.traces[index]={gseaColor:role==='gsea_es'?trace.line?.color:trace.marker?.color});try{queueRestyle(g,{[key]:useCustomColors?primary:original.gseaColor},[index]);}catch(_err){}}return;}if(role==='node'||role==='edge'||role==='size_legend'||String(meta.bra_pca_group||'').trim())return;if(preserveCircosSemantic&&['rich_factor_track','down_track','up_track','count_track','ontology_track','significance_track','legend_only','chord_term_sector','chord_gene_sector','chord_gene_links','chord_selection_overlay','chord_label_leaders'].includes(role))return;let saved=plotStyle.traces[index];if(!saved){saved=plotStyle.traces[index]={markerColor:trace.marker?.color,markerColors:Array.isArray(trace.marker?.colors)?[...trace.marker.colors]:trace.marker?.colors,markerColorscale:trace.marker?.colorscale,lineColor:trace.line?.color,fillcolor:trace.fillcolor,colorscale:trace.colorscale,customized:false};}const update={};if(useCustomColors){const colorGroup=String(meta.bra_color_group||'').trim();if(colorGroup&&!Object.prototype.hasOwnProperty.call(plotStyle.groupIndices,colorGroup))plotStyle.groupIndices[colorGroup]=Object.keys(plotStyle.groupIndices).length;const colorIndex=colorGroup?plotStyle.groupIndices[colorGroup]:index,ontologyCode={"BIOLOGICAL PROCESS":"BP","MOLECULAR FUNCTION":"MF","CELLULAR COMPONENT":"CC"}[colorGroup.toUpperCase()]||colorGroup.toUpperCase(),requestedOntologyColor=String(ontologyColors[ontologyCode]||''),chosen=/^#[0-9a-f]{6}$/i.test(requestedOntologyColor)?requestedOntologyColor:(ontologyCode==='MF'?primary:ontologyCode==='BP'?secondary:(colorGroup?(colorIndex===0?primary:(colorIndex===1?secondary:(saved.markerColor??trace.marker?.color??primary))):(index%2?secondary:primary))),markerValues=markerSequence(trace.marker?.color)||markerSequence(g._fullData?.[index]?.marker?.color),numericMarker=Boolean(markerValues&&markerValues.some(value=>Number.isFinite(Number(value)))),sharedColoraxis=Boolean(trace.marker?.coloraxis);if(kind==='go_dag'&&role==='edges'){if(trace.line&&trace.line.color!==undefined)update['line.color']=primary;}else if(kind==='go_dag'&&role==='context'){if(trace.marker)update['marker.color']=secondary;}else if(kind==='go_dag'&&role==='ancestor'){}else if(String(trace.type||'')==='heatmap'){update.colorscale=palette;}else if(numericMarker&&!sharedColoraxis){update['marker.colorscale']=palette;}else if(Array.isArray(trace.marker?.colors)){update['marker.colors']=[trace.marker.colors.map((_value,i)=>i%2?secondary:primary)];}else if(!numericMarker&&trace.marker&&trace.marker.color!==undefined){update['marker.color']=chosen;}if(kind!=='go_dag'&&trace.line&&trace.line.color!==undefined)update['line.color']=chosen;if(trace.fillcolor!==undefined)update.fillcolor=chosen;saved.customized=true;}else if(saved.customized){update['marker.color']=saved.markerColor===undefined?null:saved.markerColor;update['marker.colors']=saved.markerColors===undefined?null:[saved.markerColors];update['marker.colorscale']=saved.markerColorscale===undefined?null:saved.markerColorscale;update['line.color']=saved.lineColor===undefined?null:saved.lineColor;update.fillcolor=saved.fillcolor===undefined?null:saved.fillcolor;update.colorscale=saved.colorscale===undefined?null:saved.colorscale;saved.customized=false;}if(Object.keys(update).length)try{queueRestyle(g,update,[index]);}catch(_err){}});
  const coloraxisUpdate={};for(const key of Object.keys(g.layout||{})){if(!/^coloraxis\d*$/.test(key))continue;if(!(key in plotStyle.coloraxes))plotStyle.coloraxes[key]=g.layout?.[key]?.colorscale;if(useCustomColors)coloraxisUpdate[key+'.colorscale']=palette;else if(plotStyle.coloraxes[key]!==undefined)coloraxisUpdate[key+'.colorscale']=plotStyle.coloraxes[key];}if(Object.keys(coloraxisUpdate).length)try{queueRelayout(g,coloraxisUpdate);}catch(_err){}
  const networkState=window.__braSpecializedNetworkStyleState||(window.__braSpecializedNetworkStyleState={traces:{},arrows:{}});
  (g.data||[]).forEach((trace,index)=>{const group=String(traceMeta(trace).bra_pca_group||'').trim(),requested=sampleGroupColors[group];if(group&&/^#[0-9a-f]{6}$/i.test(String(requested||''))&&trace.marker)try{queueRestyle(g,{'marker.color':requested},[index]);}catch(_err){}});
  (g.data||[]).forEach((trace,index)=>{
    const meta=traceMeta(trace),role=String(meta.bra_role||'');
    if(role==='node'){
      const group=String(meta.bra_group||trace.name||'Network node');
      if(!networkState.traces[index])networkState.traces[index]={color:trace.marker?.color,name:trace.name,hovertext:Array.isArray(trace.hovertext)?[...trace.hovertext]:trace.hovertext};
      const requested=/^#[0-9a-f]{6}$/i.test(String(nodeColors[group]||''))?nodeColors[group]:networkState.traces[index].color;
      const rawModule=String(meta.bra_module_raw||''),renamed=rawModule&&String(moduleNames[rawModule]||'').trim(),traceUpdate={};
      if(requested!==undefined)traceUpdate['marker.color']=requested;
      if(rawModule){const display=renamed||rawModule,newName=display,originalHover=networkState.traces[index].hovertext;traceUpdate.name=newName;traceUpdate.legendgroup=newName;if(Array.isArray(originalHover))traceUpdate.hovertext=[originalHover.map(value=>replaceModuleLabel(value,rawModule,display))];}
      if(Object.keys(traceUpdate).length)try{queueRestyle(g,traceUpdate,[index]);}catch(_err){}
    }else if(role==='edge'){
      if(!networkState.traces[index])networkState.traces[index]={color:trace.line?.color};
      const requested=edgeColor||networkState.traces[index].color;
      if(requested!==undefined)try{queueRestyle(g,{'line.color':requested},[index]);}catch(_err){}
    }
  });
  if(edgeColor){
    plotAnnotations.forEach((annotation,index)=>{if(annotation?.showarrow){if(!(index in networkState.arrows))networkState.arrows[index]=annotation.arrowcolor;try{queueRelayout(g,{[`annotations[${index}].arrowcolor`]:edgeColor});}catch(_err){}}});
  }
  for(const [index,trace] of (g.data||[]).entries()){
    const name=trace.__braAppearanceGroup,color=String(sampleGroupColors[name]||'');if(!/^#[0-9a-f]{6}$/i.test(color))continue;
    const original=plotStyle.traces[index]||{},style={};if(trace.marker)style['marker.color']=groupColorWithAlpha(color,original.markerColor||trace.marker.color);if(trace.line)style['line.color']=groupColorWithAlpha(color,original.lineColor||trace.line.color);if(Object.keys(style).length)queueRestyle(g,style,[index]);
  }
  const indices=[...traceChanges.keys()],attributes=[...new Set([...traceChanges.values()].flatMap(row=>Object.keys(row)))],styles=Object.fromEntries(attributes.map(key=>[key,indices.map(index=>traceChanges.get(index)[key])]));
  if(['module_expression_heatmap','enrichment_dot','enrichment_rich_factor'].includes(kind)&&adaptive.update.annotations){for(const key of Object.keys(layoutChanges))if(key.startsWith('annotations['))delete layoutChanges[key];layoutChanges.annotations=adaptive.update.annotations;}
  await Plotly.update(g,styles,layoutChanges,indices);
  await applyLFCDisplay(g,p.deLfcDisplay);
  await compactNativeGradients(g);
  if(g?.layout?.meta?.bra_kind==='single_gene_expression'){
    setSingleGeneStatisticMode(g,selectionInfoEnabled());
    if(selectionInfoEnabled())scheduleSingleGeneStatistics(g);
  } else if(g.__braPrimarySelection)setTimeout(()=>refreshPersistentSelection(g),80);
}
function traceMeta(trace){return trace&&trace.meta&&typeof trace.meta==='object'?trace.meta:{};}
function applyView(g,view){const kind=g?.layout?.meta?.bra_kind;if(!kind||!view)return;g.__braView=view;
  if(kind==='go_dag'){
    const context=view==='context',branch=context?'':String(view).replace(/^dag_/,'');
    (g.data||[]).forEach((tr,i)=>{const m=traceMeta(tr),show=context?(m.bra_view==='context'):(m.bra_view==='dag'&&m.bra_branch===branch);try{Plotly.restyle(g,{visible:show},[i]);}catch(_err){}});
    const branchRanges=g.layout?.meta?.bra_branch_ranges||{},branchYRanges=g.layout?.meta?.bra_branch_y_ranges||{},contextAxes={'showline':true,'linecolor':'#000000','linewidth':1.25,'ticks':'outside','tickcolor':'#000000','zeroline':false,'showgrid':false},rel=context?{'xaxis.domain':[0,.001],'xaxis.visible':false,'yaxis.visible':false,'xaxis2.domain':[.05,.98],'xaxis2.visible':true,'yaxis2.visible':true,'xaxis2.showline':contextAxes.showline,'xaxis2.linecolor':contextAxes.linecolor,'xaxis2.linewidth':contextAxes.linewidth,'xaxis2.ticks':contextAxes.ticks,'xaxis2.tickcolor':contextAxes.tickcolor,'xaxis2.zeroline':contextAxes.zeroline,'xaxis2.showgrid':contextAxes.showgrid,'yaxis2.showline':contextAxes.showline,'yaxis2.linecolor':contextAxes.linecolor,'yaxis2.linewidth':contextAxes.linewidth,'yaxis2.ticks':contextAxes.ticks,'yaxis2.tickcolor':contextAxes.tickcolor,'yaxis2.zeroline':contextAxes.zeroline,'yaxis2.showgrid':contextAxes.showgrid,'showlegend':false}:{'xaxis.domain':[.01,.94],'xaxis.range':branchRanges[branch]||null,'xaxis.visible':false,'yaxis.range':branchYRanges[branch]||null,'yaxis.autorange':false,'yaxis.visible':false,'xaxis2.domain':[.999,1],'xaxis2.visible':false,'yaxis2.visible':false,'showlegend':true,'margin.l':64,'margin.r':150};
    try{Promise.resolve(Plotly.relayout(g,rel)).then(()=>{const state=colorbarState(g);state.domains=context?{xaxis2:[.05,.98]}:{xaxis:[.01,.94]};queueColorbarReflow(g);safeResize(g);}).catch(()=>{});}catch(_err){}
  } else if(kind==='go_landscape'){
    const target=view==='categories'?'categories':'gene_length';
    (g.data||[]).forEach((tr,i)=>{const m=traceMeta(tr),show=m.bra_view===target;try{Plotly.restyle(g,{visible:show},[i]);}catch(_err){}});
    const meta=g.layout.meta||{},annotations=target==='categories'?(meta.bra_category_annotations||[]):(meta.bra_gene_annotations||[]);
    try{Plotly.relayout(g,{'xaxis.visible':target==='gene_length','yaxis.visible':target==='gene_length','annotations':annotations});}catch(_err){}
  }
  setTimeout(()=>send({type:'bra-specialized-capabilities',capabilities:plotCapabilities(g)}),80);
}
function compactGradientGeometry(graph,targetX){
  const width=Math.max(1,graph.clientWidth),rect=graph.getBoundingClientRect();let target=Number.isFinite(Number(targetX))?Number(targetX):width-96;
  try{if(!Number.isFinite(Number(targetX))){const embedded=window.parent!==window,doc=embedded?window.parent.document:document,button=doc.getElementById('toolbarDownload'),host=embedded?window.frameElement?.getBoundingClientRect():rect;if(button&&host){const box=button.getBoundingClientRect();if(box.width)target=box.left+box.width/2-host.left;}}}catch(_error){}
  target=Math.max(width*.55,Math.min(width-66,target));
  return {right:Math.max(92,width-target+32),bar:{xref:'container',x:(target-7)/width,xanchor:'left',xpad:0,y:.5,yanchor:'middle',len:.8,thickness:14,outlinewidth:.5}};
}

function compactNativeGradientEligible(g){return ['de_gene_rank','multi_contrast_enrichment'].includes(g?.layout?.meta?.bra_kind)||(g.data||[]).some(t=>t.type==='heatmap');}
async function compactNativeGradients(g){
  if(!compactNativeGradientEligible(g)||g.__braGradientMoved||g.__braColorbarState?.dragging)return;
  const geometry=compactGradientGeometry(g,g.__braLastAppearance?.colorbarTargetX),state=colorbarState(g),work=[];state.applying=true;
  try{if(g.layout.meta?.bra_kind==='multi_contrast_enrichment'&&(g.data||[]).some(t=>t.meta?.bra_role==='size_legend')){const size=g._fullLayout._size,center=(geometry.bar.x*g._fullLayout.width+7-size.l)/size.w,annotations=(g.layout.annotations||[]).map(a=>a.name==='BRA_SIZE_KEY_TITLE'?{...a,x:center,xanchor:'center',align:'center',width:110,font:{...(a.font||{}),size:12}}:a);await Plotly.relayout(g,{'xaxis2.domain':[center-.5/size.w,center+.5/size.w],'xaxis2.range':[-.5,.5],annotations});}for(const d of colorbarCandidates(g)){const values={...geometry.bar,...(g.layout.meta?.bra_kind==='multi_contrast_enrichment'?{len:.42,y:.34}:{}),'title.side':'right'};if(d.kind==='layout'){work.push(Plotly.relayout(g,Object.fromEntries(Object.entries(values).map(([key,value])=>[d.layoutKey+'.colorbar.'+key,value]))));}else work.push(Plotly.restyle(g,Object.fromEntries(Object.entries(values).map(([key,value])=>[d.path+'.'+key,value])),[d.traceIndex]));state.bars[d.key]={descriptor:d,x:geometry.bar.x,y:.5};}await Promise.all(work);state.marginRight=Number(g.layout.margin?.r)||geometry.right;}finally{state.applying=false;}
}

function colorbarCandidates(g){
  const candidates=[],seen=new Set(),add=item=>{if(item&&!seen.has(item.key)){seen.add(item.key);candidates.push(item);}};
  for(const key of Object.keys(g?._fullLayout||{})){if(/^coloraxis\d*$/.test(key)&&g._fullLayout[key]?.showscale!==false)add({kind:'layout',layoutKey:key,key:'layout:'+key});}
  (g?._fullData||[]).forEach((trace,index)=>{const input=g?.data?.[index]||trace;if(trace?.marker?.showscale===true&&!trace?.marker?.coloraxis)add({kind:'trace',traceIndex:index,path:'marker.colorbar',uid:String(trace.uid||input?.uid||''),key:'trace:'+index+':marker.colorbar'});if(trace?.showscale===true&&!trace?.coloraxis)add({kind:'trace',traceIndex:index,path:'colorbar',uid:String(trace.uid||input?.uid||''),key:'trace:'+index+':colorbar'});});
  return candidates;
}
function colorbarPosition(g,descriptor){
  let source,full;if(descriptor.kind==='layout'){source=g?.layout?.[descriptor.layoutKey]?.colorbar;full=g?._fullLayout?.[descriptor.layoutKey]?.colorbar;}else{const input=g?.data?.[descriptor.traceIndex],computed=g?._fullData?.[descriptor.traceIndex];source=descriptor.path==='marker.colorbar'?input?.marker?.colorbar:input?.colorbar;full=descriptor.path==='marker.colorbar'?computed?.marker?.colorbar:computed?.colorbar;}
  const x=Number(source?.x),y=Number(source?.y),fullX=Number(full?.x),fullY=Number(full?.y);return {x:Number.isFinite(x)?x:(Number.isFinite(fullX)?fullX:1.02),y:Number.isFinite(y)?y:(Number.isFinite(fullY)?fullY:.5)};
}
function cartesianDomains(g){const domains={};for(const key of Object.keys(g?._fullLayout||{})){if(!/^xaxis\d*$/.test(key))continue;const input=g?.layout?.[key],full=g?._fullLayout?.[key];if(input?.visible===false||full?.visible===false)continue;const domain=Array.isArray(input?.domain)?input.domain:full?.domain;if(Array.isArray(domain)&&domain.length===2&&domain.every(value=>Number.isFinite(Number(value))))domains[key]=domain.map(Number);}return domains;}
function colorbarState(g){
  if(g.__braColorbarState)return g.__braColorbarState;const full=g?._fullLayout||{},explicitRight=Number(g?.layout?.margin?.r),computedRight=Number(full?.margin?.r),state={marginRight:Number.isFinite(explicitRight)?explicitRight:(Number.isFinite(computedRight)?computedRight:170),bars:{},domains:cartesianDomains(g),applying:false,frame:0};for(const item of colorbarCandidates(g))state.bars[item.key]={descriptor:item,...colorbarPosition(g,item)};g.__braColorbarState=state;return state;
}
function positionColorbar(g,descriptor,x,y){try{return descriptor.kind==='layout'?Promise.resolve(Plotly.relayout(g,{[descriptor.layoutKey+'.colorbar.x']:x,[descriptor.layoutKey+'.colorbar.y']:y})):Promise.resolve(Plotly.restyle(g,{[descriptor.path+'.x']:x,[descriptor.path+'.y']:y},[descriptor.traceIndex]));}catch(_err){return Promise.resolve();}}
function isColorbarEdit(update){return Boolean(update&&typeof update==='object'&&Object.keys(update).some(key=>/(?:^|\.)colorbar\.(?:x|y|xanchor|yanchor)$/.test(String(key))));}
function colorbarOccupiesRight(g,positions){const anchoredRight=positions.some(item=>Number.isFinite(item.x)&&item.x>=.97),size=g?._fullLayout?._size,rect=g?.getBoundingClientRect?.(),bars=[...(g?.querySelectorAll?.('g.colorbar')||[])];if(size&&rect&&bars.length){const paperRight=rect.left+Number(size.l||0)+Number(size.w||0);return anchoredRight||bars.some(bar=>{const box=bar.getBoundingClientRect();return box.width>0&&box.right>=paperRight+12;});}return anchoredRight;}
function domainUpdates(state,expand){const entries=Object.entries(state.domains||{});if(!entries.length)return {};const minimum=Math.min(...entries.map(([,domain])=>domain[0])),maximum=Math.max(...entries.map(([,domain])=>domain[1])),updates={};if(!expand||maximum>=.995||maximum<=minimum){for(const [key,domain] of entries)updates[key+'.domain']=[...domain];return updates;}const scale=(1-minimum)/(maximum-minimum);for(const [key,domain] of entries)updates[key+'.domain']=[minimum+(domain[0]-minimum)*scale,minimum+(domain[1]-minimum)*scale];return updates;}
function colorbarPixelGeometry(g,descriptors){const size=g?._fullLayout?._size,rect=g?.getBoundingClientRect?.();if(!size||!rect||!Number.isFinite(Number(size.w))||Number(size.w)<=0)return null;const groups=[...(g?.querySelectorAll?.('g.colorbar')||[])],paperLeft=rect.left+Number(size.l||0),paperRight=paperLeft+Number(size.w||0),items=descriptors.map((descriptor,index)=>{const classMatch=group=>{const name=String(group?.getAttribute?.('class')||'');return (descriptor.uid&&name.includes(descriptor.uid))||(descriptor.kind==='layout'&&name.includes(descriptor.layoutKey));},group=groups.find(classMatch)||groups[index],box=group?.getBoundingClientRect?.(),position=colorbarPosition(g,descriptor);return {descriptor,position,anchorX:paperLeft+position.x*Number(size.w),box};});return {size,rect,paperLeft,paperRight,items};}
function reflowForColorbars(g){
  const state=colorbarState(g);if(state.applying||!graphIsDisplayed(g)||compactNativeGradientEligible(g)&&!g.__braGradientMoved)return;if(['enrichment_dot','enrichment_rich_factor'].includes(g.layout.meta?.bra_kind)){state.movedAway=true;return;}const descriptors=colorbarCandidates(g),positions=descriptors.map(item=>colorbarPosition(g,item)),rightOccupied=colorbarOccupiesRight(g,positions),geometry=colorbarPixelGeometry(g,descriptors),requested=Number(state.userMarginRight)||0;let target=requested||(rightOccupied?state.marginRight:28);
  if(!requested&&rightOccupied&&geometry){const rightBars=geometry.items.filter(item=>item.box?.width>0&&item.box.left>=geometry.paperRight-10);if(rightBars.length){const left=Math.min(...rightBars.map(item=>item.box.left));target=Math.max(36,Math.min(state.marginRight,Math.ceil(geometry.rect.right-left+10)));}}
  const anchors=geometry?.items.map(item=>({descriptor:item.descriptor,x:item.anchorX,y:item.position.y}))||[],update={'margin.r':target,...domainUpdates(state,target<state.marginRight-1)};state.movedAway=!rightOccupied;state.applying=true;
  Promise.resolve(Plotly.relayout(g,update)).then(()=>{const size=g?._fullLayout?._size,rect=g?.getBoundingClientRect?.();if(!size||!rect||!Number.isFinite(Number(size.w))||Number(size.w)<=0)return;const paperLeft=rect.left+Number(size.l||0),width=Number(size.w);return Promise.all(anchors.map(item=>positionColorbar(g,item.descriptor,Math.max(-2,Math.min(3,(item.x-paperLeft)/width)),item.y)));}).then(()=>safeResize(g)).catch(()=>{}).finally(()=>{state.applying=false;});
}
function queueColorbarReflow(g){const state=colorbarState(g);if(state.frame)cancelAnimationFrame(state.frame);state.frame=requestAnimationFrame(()=>{state.frame=requestAnimationFrame(()=>{state.frame=0;reflowForColorbars(g);});});}
function resetColorbars(g){if(compactNativeGradientEligible(g)){g.__braGradientMoved=false;fitEmbedded(g);return;}const state=g?.__braColorbarState;if(!state||!graphIsDisplayed(g))return;state.movedAway=false;state.applying=true;Promise.resolve(Plotly.relayout(g,{'margin.r':state.marginRight,...domainUpdates(state,false)})).then(()=>{for(const saved of Object.values(state.bars))positionColorbar(g,saved.descriptor,saved.x,saved.y);return safeResize(g);}).catch(()=>{}).finally(()=>{state.applying=false;});}
function bindColorbarPointerDrag(g){
  if(!g||g.__braColorbarPointerBound)return;g.__braColorbarPointerBound=true;
  g.addEventListener('pointerdown',event=>{
    if(event.button!==0||event.target?.closest?.('.modebar'))return;const group=event.target?.closest?.('g.colorbar');if(!group)return;
    const groups=[...(g.querySelectorAll?.('g.colorbar')||[])],index=groups.indexOf(group),candidates=colorbarCandidates(g),className=String(group.getAttribute?.('class')||''),descriptor=candidates.find(item=>item.uid&&className.includes(item.uid))||candidates.find(item=>item.kind==='layout'&&className.includes(item.layoutKey))||candidates[index];if(index<0||!descriptor)return;
    const start=colorbarPosition(g,descriptor),size=g?._fullLayout?._size,graphRect=g.getBoundingClientRect(),barRect=group.getBoundingClientRect(),paperWidth=Math.max(1,Number(size?.w)||g.clientWidth||1),paperHeight=Math.max(1,Number(size?.h)||g.clientHeight||1),paperLeft=graphRect.left+Number(size?.l||0),anchorX=paperLeft+start.x*paperWidth,leftOffset=barRect.left-anchorX,rightOffset=barRect.right-anchorX,minX=Math.max(-2,(graphRect.left+4-paperLeft-leftOffset)/paperWidth),maxX=Math.min(3,(graphRect.right-4-paperLeft-rightOffset)/paperWidth),drag={id:event.pointerId,descriptor,startX:event.clientX,startY:event.clientY,valueX:start.x,valueY:start.y,paperWidth,paperHeight,minX:Math.min(minX,maxX),maxX:Math.max(minX,maxX),moved:false};
    g.__braColorbarDrag=drag;const state=colorbarState(g);state.dragging=true;g.classList.add('bra-colorbar-dragging');
    const move=moveEvent=>{const current=g.__braColorbarDrag;if(!current||moveEvent.pointerId!==current.id)return;const dx=moveEvent.clientX-current.startX,dy=moveEvent.clientY-current.startY;if(Math.hypot(dx,dy)>3)current.moved=true;const x=Math.max(current.minX,Math.min(current.maxX,current.valueX+dx/current.paperWidth)),y=Math.max(.08,Math.min(.92,current.valueY-dy/current.paperHeight));positionColorbar(g,current.descriptor,x,y);moveEvent.preventDefault();moveEvent.stopPropagation();};
    const stop=upEvent=>{const current=g.__braColorbarDrag;if(!current||upEvent.pointerId!==current.id)return;window.removeEventListener('pointermove',move,true);window.removeEventListener('pointerup',stop,true);window.removeEventListener('pointercancel',stop,true);g.__braColorbarDrag=null;g.classList.remove('bra-colorbar-dragging');const state=colorbarState(g);state.dragging=false;if(current.moved){g.__braGradientMoved=true;queueColorbarReflow(g);}upEvent.preventDefault();upEvent.stopPropagation();};
    window.addEventListener('pointermove',move,true);window.addEventListener('pointerup',stop,true);window.addEventListener('pointercancel',stop,true);event.preventDefault();event.stopPropagation();
  },true);
}
function bindColorbarDrag(g){
  if(!g||g.__braColorbarDragBound||typeof g.on!=='function')return;g.__braColorbarDragBound=true;colorbarState(g);bindColorbarPointerDrag(g);
  // Keep Plotly's native edit events as a fallback, while the pointer handler
  // supplies consistent dragging for scattergl, heatmap, polar, and DAG bars.
  g.on('plotly_relayout',update=>{const state=colorbarState(g);if(!state.applying&&!state.dragging&&isColorbarEdit(update)&&!(['enrichment_dot','enrichment_rich_factor'].includes(g.layout.meta?.bra_kind)&&'xaxis.domain' in update))queueColorbarReflow(g);});
  g.on('plotly_restyle',update=>{const state=colorbarState(g),payload=Array.isArray(update)?update[0]:update;if(!state.dragging&&isColorbarEdit(payload))queueColorbarReflow(g);});
}
function numericRange(axis){if(!axis||!Array.isArray(axis.range)||axis.range.length!==2)return null;const a=Number(axis.range[0]),b=Number(axis.range[1]);return Number.isFinite(a)&&Number.isFinite(b)?[a,b]:null;}
function polarZoom(g,factor){const polar=g?.layout?.polar;if(!polar)return false;const domain=polar.domain||{},x=Array.isArray(domain.x)?domain.x:[0,1],y=Array.isArray(domain.y)?domain.y:[0,1],state=window.__braPolarZoomState||(window.__braPolarZoomState={original:{x:[...x],y:[...y]},current:{x:[...x],y:[...y]}}),grow=factor<1?1.10:0.91,cx=(state.original.x[0]+state.original.x[1])/2,cy=(state.original.y[0]+state.original.y[1])/2,ow=state.original.x[1]-state.original.x[0],oh=state.original.y[1]-state.original.y[0],w=Math.max(ow*.72,Math.min(Math.min(.92,ow*1.55),(state.current.x[1]-state.current.x[0])*grow)),h=Math.max(oh*.72,Math.min(Math.min(.96,oh*1.28),(state.current.y[1]-state.current.y[0])*grow)),nx=[cx-Math.min(w,2*Math.min(cx-.01,.99-cx))/2,cx+Math.min(w,2*Math.min(cx-.01,.99-cx))/2],ny=[cy-Math.min(h,2*Math.min(cy-.01,.99-cy))/2,cy+Math.min(h,2*Math.min(cy-.01,.99-cy))/2];state.current={x:nx,y:ny};try{Plotly.relayout(g,{'polar.domain.x':nx,'polar.domain.y':ny});}catch(_err){}return true;}
function shiftedDomain(domain,delta){const width=domain[1]-domain[0],lo=Math.max(.01,Math.min(.99-width,domain[0]+delta));return [lo,lo+width];}
function bindPolarPan(g){if(g?.layout?.meta?.bra_kind!=='enrichment_circos')return;const domain=g.layout?.polar?.domain||{},initialX=Array.isArray(domain.x)?domain.x:[0,1],initialY=Array.isArray(domain.y)?domain.y:[0,1];if(!window.__braPolarZoomState)window.__braPolarZoomState={original:{x:[...initialX],y:[...initialY]},current:{x:[...initialX],y:[...initialY]}};let drag=null;window.__braPolarPanEnabled=true;g.style.cursor='grab';if(!g.__braPolarHoverBound){g.__braPolarHoverBound=true;g.on('plotly_hover',event=>{g.__braPolarHoverDatum=Boolean((event?.points||[]).some(point=>String(g?.data?.[Number(point?.curveNumber)]?.type||'').toLowerCase()==='barpolar'));});g.on('plotly_unhover',()=>{g.__braPolarHoverDatum=false;});}g.addEventListener('pointerdown',event=>{if(!window.__braPolarPanEnabled||event.button!==0||event.target?.closest?.('.modebar')||polarHoverDatumActive(g)||eventHitsPlotDatum(g,event))return;const state=window.__braPolarZoomState;if(!state)return;drag={id:event.pointerId,x:event.clientX,y:event.clientY,startX:[...state.current.x],startY:[...state.current.y],started:false};});g.addEventListener('pointermove',event=>{if(!drag||event.pointerId!==drag.id)return;const dx=event.clientX-drag.x,dy=event.clientY-drag.y;if(!drag.started&&Math.hypot(dx,dy)<11)return;if(!drag.started){drag.started=true;try{g.setPointerCapture(event.pointerId);}catch(_err){}g.style.cursor='grabbing';}const rect=g.getBoundingClientRect(),nx=shiftedDomain(drag.startX,dx/Math.max(1,rect.width)),ny=shiftedDomain(drag.startY,-dy/Math.max(1,rect.height)),state=window.__braPolarZoomState;state.current={x:nx,y:ny};try{Plotly.relayout(g,{'polar.domain.x':nx,'polar.domain.y':ny});}catch(_err){}event.preventDefault();});const stop=event=>{if(!drag||event.pointerId!==drag.id)return;drag=null;g.style.cursor=window.__braPolarPanEnabled?'grab':'';};g.addEventListener('pointerup',stop);g.addEventListener('pointercancel',stop);}
function zoom(g,factor){if(g?.layout?.meta?.bra_kind==='enrichment_circos'&&polarZoom(g,factor))return;const update={};for(const key of ['xaxis','yaxis','xaxis2','yaxis2']){const axis=g?._fullLayout?.[key],r=numericRange(axis);if(!r)continue;const mid=(r[0]+r[1])/2,half=(r[1]-r[0])*factor/2;update[key+'.range']=[mid-half,mid+half];}if(Object.keys(update).length)try{Plotly.relayout(g,update);}catch(_err){}}
function resetView(g){if(g.__braGseaInitialView)return focusGsea(g,{resetView:true});resetColorbars(g);const topVariable=g?.layout?.meta?.bra_kind==='top_variable_gene_heatmap';Promise.resolve(queueSelectionClear(g,{restoreTopVariable:topVariable})).then(()=>{if(topVariable)return;if(g?.layout?.meta?.bra_kind==='go_dag'){applyView(g,g.__braView||'dag_BP');return;}const polarState=window.__braPolarZoomState;if(g?.layout?.meta?.bra_kind==='enrichment_circos'&&polarState){polarState.current={x:[...polarState.original.x],y:[...polarState.original.y]};try{Plotly.relayout(g,{'polar.domain.x':polarState.original.x,'polar.domain.y':polarState.original.y});}catch(_err){}return;}try{const update={'xaxis.autorange':true,'yaxis.autorange':true,'xaxis2.autorange':true,'yaxis2.autorange':true};if(g.__braGseaInitialView)for(const [axis,range] of Object.entries(g.__braGseaInitialView)){update[axis+'.range']=[...range];update[axis+'.autorange']=false;}if(g.__braLegendDefault){update['legend.x']=g.__braLegendDefault.x;update['legend.y']=g.__braLegendDefault.y;}Promise.resolve(Plotly.relayout(g,update)).then(()=>queueFigureSnapshot(g));}catch(_err){}});}
function applyDEContrast(g,p){
  const allowed=['de_gene_rank_interactive.html','de_pvalue_histogram_interactive.html','de_upset_interactive.html','fold_change_comparison_interactive.html','de_venn_interactive.html'];
  if(!Number.isSafeInteger(p.requestId)||p.requestId<=0||!allowed.includes(p.view))return;
  const clone=value=>JSON.parse(JSON.stringify(value,(_key,item)=>ArrayBuffer.isView(item)?Array.from(item):item)),caption=value=>String(value||'').replace(/\bversus\b/gi,'vs').trim();
  const comparisonLayout=value=>Array.isArray(value)?value.map(comparisonLayout):value&&typeof value==='object'?Object.fromEntries(Object.entries(value).map(([key,item])=>[key,key==='title'&&typeof item==='string'?{text:caption(item)}:comparisonLayout(item)])):typeof value==='string'?caption(value):value;
  const work=async()=>{
    await queueSelectionClear(g,{restoreTopVariable:true});
    let data,layout;
    if(p.view==='de_venn_interactive.html'){
      g.__braVennMenus??=clone(g.layout.updatemenus||[]);const buttons=g.__braVennMenus.flatMap(menu=>menu.buttons||[]),button=Number.isSafeInteger(p.subset)?buttons[p.subset]:null;
      if(!button)throw new Error('No retained Venn data for the selected subset.');
      await Plotly.update(g,clone(button.args[0]),comparisonLayout(button.args[1]||{}),button.args[2]);
      await Plotly.relayout(g,{updatemenus:[],showlegend:g.__braLastAppearance?.showLegend!==false});
      g.__braSelectionTraceCache=null;g.__braFoldGuidePad=1;window.__braSpecializedAxisSpacingState=undefined;fitEmbedded(g);send({type:'bra-specialized-capabilities',capabilities:plotCapabilities(g)});queueFigureSnapshot(g);return;
    }
    if(['de_gene_rank_interactive.html','de_pvalue_histogram_interactive.html'].includes(p.view)){
      g.__braContrastSource??=clone({data:g.data,menus:g.layout.updatemenus||[]});
      const source=g.__braContrastSource,button=source.menus.flatMap(menu=>menu.buttons||[]).find(button=>caption(button.label)===caption(p.contrast));
      if(!button&&source.data.length===1)data=clone(source.data);
      else {if(!Array.isArray(button?.args?.[0]?.visible))throw new Error('No retained plot data for '+p.contrast);data=source.data.filter((_trace,index)=>button.args[0].visible[index]).map(trace=>({...clone(trace),name:caption(trace.name),visible:true,selectedpoints:null}));}
      layout={...g.layout,...comparisonLayout(button?.args?.[1]||{}),updatemenus:[],annotations:[],shapes:[],datarevision:p.requestId};
      if(typeof layout.title==='string')layout.title={text:caption(layout.title)};
      for(const axis of ['xaxis','yaxis'])layout[axis]={...(layout[axis]||{}),autorange:true,range:null};
    }else{
      if(!Array.isArray(p.figure?.data)||!p.figure.layout||typeof p.figure.layout!=='object')throw new Error('The comparison figure is missing.');
      data=p.figure.data;layout={...g.layout,...p.figure.layout,datarevision:p.requestId};
    }
    await Plotly.react(g,data,layout,g._context||{});
    if(p.view==='fold_change_comparison_interactive.html'){
      // A comparison replacement clears annotations/shapes from the old pair.
      // Rebuild structural summaries/guides before acknowledging the new pair.
      g.__braFoldCornerFit=null;g.__braFoldGuidePad=1;
      await refreshDERegions(g);
    }
    g.__braSelectionTraceCache=null;g.__braRankOriginalCustomdata=null;
    window.__braSpecializedLabelState=undefined;window.__braSpecializedPlotColorState=undefined;
    if(p.view==='de_upset_interactive.html'){g.__braLegendDefaults=null;window.__braSpecializedAxisSpacingState=undefined;}
    await refreshRankedGeneProducts(g);formatPopupFieldTemplates(g);queueFigureSnapshot(g);
  };
  g.__braContrastWork=Promise.resolve(g.__braContrastWork).catch(()=>{}).then(work);
  g.__braContrastWork.then(()=>send({type:'bra-de-contrast-applied',requestId:p.requestId}),error=>send({type:'bra-de-contrast-applied',requestId:p.requestId,error:String(error.message||error)}));
}
function command(g,p){const cmd=p.command;if(g?.layout?.meta?.bra_kind==='enrichment_circos'&&['pan','zoom','select','lasso'].includes(cmd)){window.__braPolarPanEnabled=false;g.style.cursor='';return;}if(['pan','zoom','select','lasso'].includes(cmd)){window.__braPolarPanEnabled=cmd==='pan';try{Plotly.relayout(g,{dragmode:cmd});}catch(_err){}}else if(cmd==='zoomIn')zoom(g,.72);else if(cmd==='zoomOut')zoom(g,1.38);else if(cmd==='reset')resetView(g);else if(cmd==='clearSelection')queueSelectionClear(g,{restoreTopVariable:true});else if(cmd==='export'){const fmt=document.getElementById('braExportFormat'),wanted=String(p.format||'').toLowerCase();if(fmt&&[...fmt.options].some(option=>option.value===wanted))fmt.value=wanted;window.BRA_exportCurrentPlot?.(p);}}
function fitPlotLabelRows(labels,width,heights,font={},keepBreaks=false){
  const canvas=document.createElement('canvas'),context=canvas.getContext('2d'),decoder=document.createElement('textarea'),escape=value=>String(value).replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;'),plain=value=>{decoder.innerHTML=String(value).replace(/<br\s*\/?>/gi,' ').replace(/<[^>]*>/g,'');return decoder.value.trim();},requested=Math.max(6,Number(font.size)||13),family=font.family||'Segoe UI';
  let result=[];
  for(let size=requested;size>=6;size=Math.max(6,size-.5)){
    context.font=`${font.italic?'italic ':''}${font.bold?'700 ':''}${size}px ${family}`;
    const wrap=value=>{const words=[];for(const token of plain(value).split(/\s+/)){let part='';for(const letter of token){if(part&&context.measureText(part+letter).width>width){words.push(part);part=letter;}else part+=letter;}if(part)words.push(part);}const lines=[];let line='';for(const word of words){const next=line?line+' '+word:word;if(line&&context.measureText(next).width>width){lines.push(line);line=word;}else line=next;}if(line)lines.push(line);return lines.length?lines:[''];};
    result=labels.map(value=>(keepBreaks?String(value).split(/<br\s*\/?>/i):[value]).flatMap(wrap));
    if(result.every((lines,index)=>lines.length*size*1.25<=Math.max(1,(Array.isArray(heights)?heights[index]:heights)-5))||size===6)return {size,text:result.map(lines=>lines.map(escape).join('<br>'))};
  }
}

function fitHeatmapLabelLayout(spec){
  const font={size:13,family:'Segoe UI',...(spec.font||{})},size=Math.max(6,Number(font.size)||13),width=Math.max(1,spec.width),height=Math.max(1,spec.height),manual=spec.manual||{},base=spec.margin||{},canvas=document.createElement('canvas'),ctx=canvas.getContext('2d'),decoder=document.createElement('textarea');
  const plain=value=>{decoder.innerHTML=String(value??'').replace(/<br\s*\/?>/gi,' ').replace(/<[^>]*>/g,'');return decoder.value;},setFont=value=>ctx.font=`${font.italic?'italic ':''}${font.bold?'700 ':''}${value}px ${font.family}`,measure=value=>ctx.measureText(plain(value)).width;
  setFont(size);
  const xValues=spec.xValues||[],yValues=spec.yValues||[],xLabels=spec.xLabels||xValues,yLabels=spec.yLabels||yValues,right=Number(manual.r)||Math.max(105,Math.min(130,Number(base.r)||115)),top=Number(manual.t)||Number(base.t)||24,hasYTitle=Boolean(spec.yTitle),maxY=Math.max(0,...yLabels.map(measure)),minimumMatrix=Math.max(180,Math.min(360,xValues.length*80)),maxLeft=Math.max(60,Math.min(440,width*.46,width-right-minimumMatrix)),left=Number(manual.l)||Math.min(maxLeft,Math.max(hasYTitle?94:72,maxY+(hasYTitle?54:24))),paperWidth=Math.max(1,width-left-right),capBottom=Math.max(64,Math.min(150,height*.19)),shortX=xLabels.every(value=>plain(value).length<=3),angle=xValues.length>6&&!shortX?-90:0;
  const xStep=xValues.length>18&&!shortX?Math.max(1,Math.ceil(xValues.length/Math.max(1,Math.floor(paperWidth/22)))):1,xIndices=xValues.map((_v,i)=>i).filter(i=>i%xStep===0),columnWidth=paperWidth/Math.max(1,xValues.length)*xStep,xFont={...font,size:angle?Math.min(size,14):size},labelWidth=angle?capBottom-(spec.xTitle?26:12):Math.max(20,columnWidth-14);
  if(!angle){for(;xFont.size>6;xFont.size-=.5){setFont(xFont.size);if(xLabels.every(value=>plain(value).split(/\s+/).every(word=>measure(word)<=labelWidth)))break;}}
  const xFit=fitPlotLabelRows(xIndices.map(i=>xLabels[i]),labelWidth,angle?columnWidth:capBottom-(spec.xTitle?26:12),xFont,!angle);setFont(xFit.size);
  const xExtent=angle?Math.max(0,...xFit.text.flatMap(value=>String(value).split('<br>').map(measure))):Math.max(1,...xFit.text.map(value=>String(value).split('<br>').length))*xFit.size*1.35,bottom=Number(manual.b)||Math.ceil(xExtent+20+(spec.xTitle?28:0)),paperHeight=Math.max(1,height-top-bottom),maxYTicks=Math.max(1,Math.floor(paperHeight/(Math.min(size,13)*1.5+5))),yStep=yValues.length>45?Math.max(1,Math.ceil(yValues.length/maxYTicks)):1,yIndices=yValues.map((_v,i)=>i).filter(i=>i%yStep===0),yFit=fitPlotLabelRows(yIndices.map(i=>yLabels[i]),Math.max(30,left-(hasYTitle?48:20)),paperHeight/Math.max(1,yValues.length)*yStep,font);
  const emphasis=(texts,labels,indices)=>texts.map((text,i)=>/<b(?:\s|>)/i.test(String(labels[indices[i]]))?'<b>'+text+'</b>':text);
  return {margin:{l:left,r:right,t:top,b:bottom},x:{tickmode:'array',tickvals:xIndices.map(i=>xValues[i]),ticktext:emphasis(xFit.text,xLabels,xIndices),tickangle:angle,tickfont:{family:font.family,size:xFit.size},automargin:false,ticks:'',ticklabelstandoff:10},y:{tickmode:'array',tickvals:yIndices.map(i=>yValues[i]),ticktext:emphasis(yFit.text,yLabels,yIndices),tickfont:{family:font.family,size:yFit.size},automargin:false,ticks:'',ticklabelstandoff:6},xSize:xFit.size,ySize:yFit.size};
}

function fitNativeHeatmapLabels(g,p,heat){
  const array=value=>Array.isArray(value)?value:ArrayBuffer.isView(value)?Array.from(value):[],x=array(heat.x),y=array(heat.y);if(!x.length||!y.length)return {};
  const signature=JSON.stringify([x,y,g.layout.meta?.bra_semantic_method,p.moduleNames||{}]);
  if(g.__braHeatmapLabelBasis?.signature!==signature){
    const axisValues=(axis,values)=>array(axis.tickvals).length?array(axis.tickvals):values,labels=(axis,values)=>array(axis.ticktext).length===values.length?array(axis.ticktext):values,xValues=axisValues(g.layout.xaxis||{},x),yValues=axisValues(g.layout.yaxis||{},y);
    g.__braHeatmapLabelBasis={signature,xValues,yValues,xLabels:labels(g.layout.xaxis||{},xValues),yLabels:labels(g.layout.yaxis||{},yValues)};
  }
  const font={size:Math.max(6,Number(p.fontSize)||Number(g.layout.font?.size)||13),family:p.fontFamily||g.layout.font?.family||'Segoe UI',bold:p.bold,italic:p.italic},fit=fitHeatmapLabelLayout({...g.__braHeatmapLabelBasis,width:g.clientWidth,height:Math.max(1,innerHeight-2),font,margin:g.layout.margin,xTitle:'',yTitle:'',manual:{l:p.axisLeftSpace,r:Number(p.axisRightSpace)||(g.__braGradientMoved?g.layout.margin?.r:compactGradientGeometry(g,g.__braLastAppearance?.colorbarTargetX).right),t:p.axisTopSpace,b:p.axisBottomSpace}}),update={};
  for(const [axis,spec] of [['xaxis',fit.x],['yaxis',fit.y]])for(const [key,value] of Object.entries(spec))update[axis+'.'+key]=value;
  for(const [edge,value] of Object.entries(fit.margin))update['margin.'+edge]=value;
  g.classList.add('bra-fit-heatmap-labels');g.style.setProperty('--bra-heatmap-x-size',fit.xSize+'px');g.style.setProperty('--bra-heatmap-y-size',fit.ySize+'px');update['xaxis.title.text']='';update['yaxis.title.text']='';return update;
}

function enrichmentDotSpacing(g,p={}){
  const font={size:Math.max(6,Number(p.fontSize)||Number(g.layout.font?.size)||13),family:p.fontFamily||g.layout.font?.family||'Segoe UI',bold:p.bold,italic:p.italic},axis=g.layout.yaxis||{},margin=g.layout.margin||{},height=Math.max(1,innerHeight-2),width=g.clientWidth,manual=value=>Number(value)>0?Number(value):0,right=manual(p.axisRightSpace)||24,top=manual(p.axisTopSpace)||(p.plotTitle?64:28),bottom=manual(p.axisBottomSpace)||Math.max(60,Math.min(88,font.size*2.7+24)),paperHeight=Math.max(1,height-top-bottom),legendWidth=112,gap=20,left=manual(p.axisLeftSpace)||Math.min(400,Math.max(200,width*.36),Math.max(90,width-right-legendWidth-gap-180)),paperWidth=Math.max(1,width-left-right),plotRight=Math.max(.15,1-(legendWidth+gap)/paperWidth),center=plotRight+(gap+legendWidth/2)/paperWidth,labels=(axis.tickvals||axis.categoryarray||axis.ticktext||[]).map(value=>safeHtml(String(value))),range=g._fullLayout?.yaxis?.range,span=Array.isArray(range)?Math.abs(Number(range[1])-Number(range[0])):0,rows=fitPlotLabelRows(labels,Math.max(40,left-(axis.title?.text?54:20)),paperHeight*.96/Math.max(1,labels.length+1,span),font),update={'margin.l':left,'margin.r':right,'margin.t':top,'margin.b':bottom,'xaxis.domain':[0,plotRight],'yaxis.domain':[0,1],'yaxis.ticktext':rows.text,'yaxis.tickfont':{family:font.family,size:rows.size},'yaxis.automargin':false,'xaxis.nticks':Math.max(3,Math.floor(paperWidth*plotRight/72))};
  const key=(g.data||[]).find(trace=>trace.meta?.bra_role==='size_legend'),count=key?.text?.length||0,titleIndex=(g.layout.annotations||[]).findIndex(a=>a.name==='BRA_SIZE_KEY_TITLE'),legendFont=Math.min(font.size,12),title=fitPlotLabelRows([g.layout.meta?.bra_size_key?.title||'Number of genes'],legendWidth,44,{...font,size:legendFont}),titleHeight=title.text[0].split('<br>').length*title.size*1.35;
  if(count){
    const diameter=Math.max(7,...Array.from(key.marker?.size||[]).map(Number)),keyHeight=count*(diameter+legendFont*1.3+12),keyTop=1-(titleHeight+12)/paperHeight,keyBottom=Math.max(.45,keyTop-keyHeight/paperHeight),range=Array.from(key.y||[]).map(Number);
    Object.assign(update,{'xaxis2.domain':[center-.5/paperWidth,center+.5/paperWidth],'xaxis2.range':[-.5,.5],'yaxis2.domain':[keyBottom,keyTop],'yaxis2.range':[Math.min(...range)-.85,Math.max(...range)+.75]});
    if(titleIndex>=0){update.annotations=(g.layout.annotations||[]).map(a=>({...a}));const a=update.annotations[titleIndex];update.annotations[titleIndex]={...a,x:center,y:1,xanchor:'center',yanchor:'top',text:title.text[0],font:{...(a.font||{}),size:title.size}};}
    const colorTop=keyBottom-26/paperHeight,colorHeight=Math.min(340,Math.max(90,colorTop*paperHeight-18));
    const bars=colorbarCandidates(g).filter(item=>item.kind==='layout');
    for(const bar of bars){const prefix=bar.layoutKey+'.colorbar',state=g.__braColorbarState;if(!state?.movedAway&&!state?.dragging){update[prefix+'.x']=center-8/paperWidth;update[prefix+'.xanchor']='left';update[prefix+'.xpad']=0;update[prefix+'.y']=colorTop-colorHeight/(2*paperHeight);update[prefix+'.yanchor']='middle';if(state){state.bars[bar.key]={descriptor:bar,x:update[prefix+'.x'],y:update[prefix+'.y']};state.marginRight=right;state.domains.xaxis=[0,plotRight];}}update[prefix+'.len']=colorHeight/paperHeight;update[prefix+'.thickness']=16;update[prefix+'.tickfont']={family:font.family,size:legendFont};}
  }
  g.classList.add('bra-dot-layout','bra-fit-category-labels');g.style.setProperty('--bra-fit-category-font-size',rows.size+'px');return update;
}

function functionalFigureSpacing(g,p=g?.__braLastAppearance||{}){
  const kind=String(g?.layout?.meta?.bra_kind||''),font={size:Math.max(6,Number(p.fontSize)||Number(g?.layout?.font?.size)||13),family:p.fontFamily||g.layout?.font?.family||'Segoe UI',bold:p.bold,italic:p.italic},margin=g.layout?.margin||{},update={},height=Math.max(1,window.innerHeight-(g.__braGseaHeader?.getBoundingClientRect().height||0)-2),top=Number(p.axisTopSpace)||Number(margin.t)||30,bottom=Number(p.axisBottomSpace)||Number(margin.b)||65,paperHeight=Math.max(1,height-top-bottom);let fit=false;
  if(foldComparisonPlot(g)){
    const tight=font.size>24&&height<760&&g.clientWidth<800;g.classList.toggle('bra-tight-fold-legend',tight);update['legend.font.size']=tight?16:font.size;
    const spacing=window.__braSpecializedAxisSpacingState||{},nextTop=Math.max(Number(p.axisTopSpace)||spacing.top||0,p.plotTitle?64:24),legendOffset=Math.max(54,font.size*2.1+22),nextBottom=Math.max(Number(p.axisBottomSpace)||0,p.showLegend===false?Math.max(58,font.size*2.6+14):legendOffset+Math.max((tight?16:font.size)+12,tight?Math.min(60,g.querySelector('.legend')?.getBBox?.().height||0):(g.querySelector('.legend')?.getBBox?.().height||0))+10),plotHeight=Math.max(1,height-nextTop-nextBottom);
    Object.assign(update,{'margin.t':nextTop,'margin.b':nextBottom});if(!g.__braFoldLegendMoved&&!p.legendPosition&&!['h','v'].includes(p.legendOrientation))Object.assign(update,{'legend.y':-legendOffset/plotHeight,'legend.yanchor':'top'});fit=true;
  }
  if(['enrichment_bar','multi_contrast_enrichment'].includes(kind)){
    const axis=g.layout.yaxis||{},labels=axis.ticktext||axis.categoryarray||[],domain=kind==='enrichment_bar'?[0,1]:(axis.domain||[0,1]),right=Number(p.axisRightSpace)||Number(margin.r)||35,left=Number(p.axisLeftSpace)||Math.min(360,Math.max(190,g.clientWidth*.36),Math.max(80,g.clientWidth-right-180)),width=Math.max(60,left-(axis.title?.text?55:24)),rows=fitPlotLabelRows(labels,width,paperHeight*Math.max(.1,domain[1]-domain[0])/Math.max(1,labels.length),font);
    Object.assign(update,{'margin.l':left,'yaxis.ticktext':rows.text,'yaxis.tickfont':{...(axis.tickfont||{}),family:font.family,size:rows.size},'yaxis.automargin':false});g.classList.add('bra-fit-category-labels');g.style.setProperty('--bra-fit-category-font-size',rows.size+'px');fit=true;
  }
  if(kind==='enrichment_bar'){Object.assign(update,{'yaxis.domain':[0,1],'margin.b':Number(p.axisBottomSpace)||Math.max(58,Math.ceil(font.size*2.5+18)),'xaxis.automargin':false});}
  if(['enrichment_dot','enrichment_rich_factor'].includes(kind)){Object.assign(update,enrichmentDotSpacing(g,p));fit=true;}
  if(compactNativeGradientEligible(g)&&!g.__braGradientMoved&&kind!=='multi_contrast_enrichment'){update['margin.r']=Number(p.axisRightSpace)||compactGradientGeometry(g,p.colorbarTargetX).right;fit=true;}
  if(kind==='multi_contrast_enrichment'){update['margin.r']=Number(p.axisRightSpace)||24;update['margin.autoexpand']=false;const axis=g.layout.xaxis||{},labels=(axis.ticktext||axis.categoryarray||[]).map(String),count=Math.max(1,labels.length),domain=axis.domain||[0,1],width=Math.max(1,g.clientWidth-(update['margin.l']||margin.l||70)-(update['margin.r']||margin.r||45))*(domain[1]-domain[0]),ctx=document.createElement('canvas').getContext('2d');ctx.font=(font.bold?'700 ':'')+font.size+'px '+font.family;const longest=Math.max(1,...labels.flatMap(label=>label.replace(/<br\s*\/?>/gi,' ').replace(/<[^>]*>/g,'').split(/\s+/).map(word=>ctx.measureText(word).width))),size=Math.max(7,Math.min(font.size,font.size*Math.max(12,width/count-10)/longest)),lines=Math.max(1,...labels.map(label=>label.split(/<br\s*\/?>/gi).length)),title=p.hasAxisTitleOverride?p.xAxisTitle:axis.title?.text;Object.assign(update,{'xaxis.tickfont':{family:font.family,size},'xaxis.tickangle':0,'xaxis.automargin':false,'margin.b':Number(p.axisBottomSpace)||Math.ceil(lines*size*1.35+18+(title?font.size*1.5+10:0))});g.classList.add('bra-multi-comparison','bra-dot-layout');g.style.setProperty('--bra-multi-comparison-font-size',size+'px');}
  const notes=g.layout?.meta?.bra_module_notes;
  if(kind==='module_expression_heatmap'&&Array.isArray(notes)&&notes.length){
    const domain=g.layout.xaxis2?.domain||[.65,1],left=Number(p.axisLeftSpace)||Number(margin.l)||75,right=Number(p.axisRightSpace)||compactGradientGeometry(g,p.colorbarTargetX).right,paperWidth=Math.max(1,g.clientWidth-left-right),width=Math.max(60,paperWidth*(domain[1]-domain[0])-24),total=Number(g.layout.meta.bra_module_display_rows)||1,names=p.moduleNames||{},texts=notes.map(note=>[safeHtml(names[note.module]||note.module),`${note.count} genes`,...(note.terms||[]).map(safeHtml)].join('<br>')),heights=notes.map(note=>paperHeight*Math.max(1,Number(note.display_count)||1)/total),rows=fitPlotLabelRows(texts,width,heights,font,true);
    update.annotations=(g.layout.annotations||[]).filter(a=>!String(a.name||'').startsWith('BRA_MODULE_NOTE::')).map(a=>({...a}));
    const groups=update.annotations.filter(a=>a.xref==='x'&&a.yref==='paper'&&Number(a.y)>1),matrixDomain=g.layout.xaxis?.domain||[0,.6],groupRows=fitPlotLabelRows(groups.map(a=>a.text),Math.max(20,paperWidth*(matrixDomain[1]-matrixDomain[0])/Math.max(1,groups.length)-8),22,{...font,size:Math.min(13,font.size)});
    groups.forEach((annotation,index)=>Object.assign(annotation,{name:'BRA_MODULE_GROUP::'+index,visible:true,text:groupRows.text[index],font:{...(annotation.font||{}),size:groupRows.size}}));g.classList.add('bra-fit-module-matrix');g.style.setProperty('--bra-fit-module-group-font-size',groupRows.size+'px');g.style.setProperty('--bra-fit-module-axis-font-size',Math.min(13,font.size)+'px');update['xaxis.tickfont']={...(g.layout.xaxis?.tickfont||{}),size:Math.min(13,font.size)};
    notes.forEach((note,index)=>update.annotations.push({name:'BRA_MODULE_NOTE::'+note.module,xref:'paper',yref:'y2',x:domain[0]+.01,y:note.center,text:rows.text[index].replace(/^([^<]*)(<br>|$)/,'<b>$1</b>$2'),showarrow:false,visible:true,xanchor:'left',yanchor:'middle',align:'left',width,font:{size:rows.size}}));g.style.setProperty('--bra-fit-module-font-size',rows.size+'px');fit=true;
  }
  const heat=(g.data||[]).find(trace=>trace.type==='heatmap');if(heat&&kind!=='module_expression_heatmap'){Object.assign(update,fitNativeHeatmapLabels(g,p,heat));fit=true;}
  return {fit,height,update};
}
function fitEmbedded(g){
  if(g.__braGseaChanging||!(window.parent&&window.parent!==window)||!graphIsDisplayed(g))return;document.documentElement.style.height='100%';document.documentElement.style.overflow='hidden';document.body.style.height='100%';document.body.style.overflow='hidden';const wrapper=g.parentElement;if(wrapper&&wrapper!==document.body){wrapper.style.height=window.innerHeight+'px';wrapper.style.minHeight='0';wrapper.style.maxHeight='100%';wrapper.style.overflow='hidden';}const headerHeight=g.__braGseaHeader?.getBoundingClientRect().height||0;document.documentElement.style.setProperty('--bra-gsea-header-height',headerHeight+'px');const adaptive=functionalFigureSpacing(g),h=Math.max(1,window.innerHeight-headerHeight-2);g.style.setProperty('height',h+'px','important');g.style.flex='1 1 auto';try{Promise.resolve(Plotly.relayout(g,{...adaptive.update,height:h,autosize:true})).then(()=>compactNativeGradients(g)).then(()=>safeResize(g)).catch(()=>{});}catch(_err){}
}
function focusGsea(g,{genes=[],terms=[],payload=null,resetView=false}={}){
  if(g.layout?.meta?.bra_kind==='gsea_profile'&&terms.length){const catalog=g.layout.meta.bra_enrichment_term_catalog||[];if(catalog.some(t=>String(t.id)===String(terms[0])))return showGseaTerm(g,terms[0]);const index=(g.layout.meta.bra_gsea_options||[]).findIndex(t=>String(t.id)===String(terms[0]));if(index>=0)return selectGseaProfile(g,index);}
  const revision=g.__braGseaFocusRevision=(g.__braGseaFocusRevision||0)+1;
  g.__braGseaWork=Promise.resolve(g.__braGseaWork).catch(()=>{}).then(async()=>{
    if(revision!==g.__braGseaFocusRevision)return;
    const wanted=new Set(genes),selected=new Set(terms),styles=g.__braGseaFocusStyles||(g.__braGseaFocusStyles=new Map()),overlays=[];
    for(const row of g.layout.meta.bra_gsea_term_catalog||[])if((row.genes||[]).some(gene=>wanted.has(gene)))selected.add(row.term_id);
    for(const trace of g.data)if(trace.meta?.bra_selection&&pointGenes(trace.meta.bra_selection).some(gene=>wanted.has(gene)))selected.add(trace.meta.bra_selection[1]);
    const data=g.data.filter(trace=>!isSelectionOverlay(trace)).map((trace,index)=>{
      const role=trace.meta?.bra_role,key=role+'|'+(trace.meta?.bra_selection?.[1]||index),saved=styles.get(key)||{opacity:trace.opacity,width:trace.line?.width};styles.set(key,saved);
      const copy={...trace,opacity:saved.opacity,selectedpoints:null};if(trace.line)copy.line={...trace.line,width:saved.width};
      const term=trace.meta?.bra_selection?.[1];if(selected.size&&role==='gsea_es'){copy.opacity=selected.has(term)?1:.22;copy.line.width=selected.has(term)?3.5:saved.width;}
      const points=[];(trace.customdata||[]).forEach((custom,i)=>{const members=role==='gsea_rank_metric'?[String(custom)]:role==='gsea_hits'?pointGenes(custom):[];if(members.some(gene=>wanted.has(gene)))points.push(i);});
      const drawn=g._fullData?.[index]||trace;
      if(points.length&&trace.visible!==false)overlays.push({type:'scatter',x:points.map(i=>drawn.x[i]),y:points.map(i=>drawn.y[i]),xaxis:trace.xaxis||'x',yaxis:trace.yaxis||'y',mode:'markers',marker:{size:14,symbol:'circle-open',color:'#7b2cbf',line:{width:2}},meta:'BRA_SELECTION_OVERLAY',showlegend:false,hoverinfo:'skip'});
      if(selected.size&&['gsea_global_es','gsea_nes_significance'].includes(g.layout.meta.bra_kind))copy.selectedpoints=Array.from(g.layout.meta.bra_kind==='gsea_global_es'?drawn.x||[]:trace.customdata||[],(custom,i)=>selected.has(String(custom?.[1]))||(g.layout.meta.bra_gsea_bin_terms?.[i]||[]).some(term=>selected.has(term))?i:null).filter(Number.isInteger);
      return copy;
    });
    const layout={...g.layout};if(resetView){for(const [axis,range] of Object.entries(g.__braGseaInitialView||{}))layout[axis]={...layout[axis],range:[...range],autorange:false};if(g.__braLegendDefault)layout.legend={...layout.legend,...g.__braLegendDefault};}
    // NES reset and selection are one redraw, not racing colorbar/axis relayouts.
    g.__braGseaChanging=true;try{await Plotly.react(g,[...data,...overlays],layout,g._context||{});}finally{g.__braGseaChanging=false;}
    if(revision!==g.__braGseaFocusRevision)return;g.__braHasSelection=Boolean(genes.length||terms.length);g.__braSelectedGenes=genes;
    if(resetView&&g.__braLegendDefault)send({type:'bra-specialized-legend-position',position:{...g.__braLegendDefault}});
    if(payload)send(payload);if(g.__braPendingAppearance){const appearance=g.__braPendingAppearance;delete g.__braPendingAppearance;applyAppearance(g,appearance);}fitEmbedded(g);queueFigureSnapshot(g);
  });return g.__braGseaWork;
}
function gseaClick(g,point){
  const trace=g.data[Number(point.curveNumber)],role=trace?.meta?.bra_role,custom=point.customdata??trace?.customdata?.[Number(point.pointNumber)],kind=g.layout.meta.bra_kind;
  if(kind==='gsea_global_es'){const ids=g.layout.meta.bra_gsea_bin_terms?.[Number(point.pointNumber)]||[],rows=(g.layout.meta.bra_gsea_term_catalog||[]).filter(row=>ids.includes(row.term_id));if(rows.length)focusGsea(g,{terms:ids,payload:{type:'bra-specialized-selection',label:'Gene sets in selected ES interval',term_rows:rows}});return;}
  let payload=parseSelection(trace?.meta?.bra_selection||custom);let gene=role==='gsea_hits'?pointGenes(custom)[0]:role==='gsea_rank_metric'?String(custom||''):'';
  if(gene&&!payload){const term=g.data.find(t=>t.visible!==false&&t.meta?.bra_role==='gsea_hits'&&(t.customdata||[]).some(row=>pointGenes(row).includes(gene)));payload=parseSelection(term?.meta?.bra_selection);}
  if(!payload)return;if(gene)payload.focus_gene=gene;
  if(!payload.genes.length&&kind==='gsea_nes_significance'){const row=(g.layout.meta.bra_gsea_term_catalog||[]).find(row=>row.term_id===payload.term_id);if(row)payload.term_rows=[row];}
  focusGsea(g,{terms:[payload.term_id],genes:gene?[gene]:[],payload});
}
function bindGseaLocator(g){
  if(!['gsea_profile','gsea_multi'].includes(g.layout?.meta?.bra_kind))return;
  const line=document.createElement('div');line.className='bra-gsea-locator';line.style.cssText='position:absolute;width:1px;background:rgba(110,110,110,.65);pointer-events:none;z-index:5';line.hidden=true;g.style.position='relative';g.append(line);
  g.addEventListener('pointermove',event=>{const box=g.getBoundingClientRect(),size=g._fullLayout?._size;if(!size)return;const x=event.clientX-box.left,y=event.clientY-box.top;line.hidden=x<size.l||x>size.l+size.w||y<size.t||y>size.t+size.h;if(!line.hidden){line.style.left=x+'px';line.style.top=size.t+'px';line.style.height=size.h+'px';}});
  g.addEventListener('pointerleave',()=>{line.hidden=true;});
}
function selectGseaProfile(g,index){
  const option=g.layout?.meta?.bra_gsea_options?.[index];if(!option)return Promise.resolve(false);
  const revision=g.__braGseaRevision=(g.__braGseaRevision||0)+1;g.__braGseaSelected=index;
  g.__braGseaWork=Promise.resolve(g.__braGseaWork).catch(()=>{}).then(async()=>{
    if(revision!==g.__braGseaRevision)return false;
    // One redraw avoids concurrent selectedpoint restyles on hidden WebGL traces.
    g.__braGseaChanging=true;g.__braGseaFocusRevision=(g.__braGseaFocusRevision||0)+1;g.__braGseaFocusStyles=null;g.__braHasSelection=false;g.__braPrimarySelection=null;g.__braSelectedGenes=[];cancelSelectionHover(g);suppressDeselect(g);
    const data=g.data.filter(trace=>!isSelectionOverlay(trace)).map((trace,i)=>({...trace,visible:option.visible[i],selectedpoints:null})),layout={...g.layout,annotations:(g.layout.annotations||[]).filter(a=>!String(a.name||'').startsWith('BRA_SELECTION_INFO')&&a.name!=='BRA_RANK_SELECTION'),shapes:(g.layout.shapes||[]).filter(s=>!['BRA_RANK_SELECTION','BRA_SELECTION_INFO_POINTER'].includes(s.name))};
    try{await Plotly.react(g,data,layout,g._context||{});}finally{g.__braGseaChanging=false;}
    if(revision!==g.__braGseaRevision)return false;
    updateGseaHeader(g);const trace=g.data.find((trace,i)=>option.visible[i]&&trace.meta?.bra_role==='gsea_es'),payload=parseSelection(trace?.meta?.bra_selection);
    if(g.__braPendingAppearance){const appearance=g.__braPendingAppearance;delete g.__braPendingAppearance;applyAppearance(g,appearance);}fitEmbedded(g);queueFigureSnapshot(g);return true;
  });return g.__braGseaWork;
}
function updateGseaHeader(g){
  const kind=g?.layout?.meta?.bra_kind;if(!['gsea_profile','gsea_multi'].includes(kind))return;
  if(kind==='gsea_multi'){
    if(!g.__braGseaHeader){const header=document.createElement('header');header.className='bra-gsea-header';g.parentElement.insertBefore(header,g);g.__braGseaHeader=header;document.body.classList.add('bra-gsea-workspace');if(typeof ResizeObserver==='function')new ResizeObserver(()=>fitEmbedded(g)).observe(header);}
    const signature=JSON.stringify([(g.data||[]).filter(t=>t.meta?.bra_role==='gsea_es').map(t=>[t.meta.bra_selection[1],t.line?.color]),g.__braLastAppearance?.showLegend!==false]);if(g.__braGseaLegendSignature===signature)return;g.__braGseaLegendSignature=signature;
    const legend=document.createElement('div');legend.className='bra-gsea-legend';legend.setAttribute('aria-label','Displayed gene sets');(g.data||[]).filter(t=>t.meta?.bra_role==='gsea_es').forEach(t=>{const item=document.createElement('button'),swatch=document.createElement('i'),text=t.meta.bra_selection[1]+' · '+t.meta.bra_selection[2];item.type='button';swatch.style.background=t.line.color;item.append(swatch,document.createTextNode(text));item.title=text;item.onclick=()=>{const payload=parseSelection(t.meta.bra_selection);focusGsea(g,{terms:[payload.term_id],payload});};legend.append(item);});const rank=document.createElement('span');rank.textContent='Gray shading · signed rank metric';legend.append(rank);g.__braGseaHeader.replaceChildren(legend);g.__braGseaHeader.hidden=g.__braLastAppearance?.showLegend===false;return;
  }
  const options=g.layout.meta.bra_gsea_options;if(!options?.length)return;
  if(!g.__braGseaHeader){
    const header=document.createElement('header'),description=document.createElement('div');header.className='bra-gsea-header';description.className='bra-gsea-description';description.setAttribute('aria-live','polite');header.append(description);g.parentElement.insertBefore(header,g);g.__braGseaHeader=header;document.body.classList.add('bra-gsea-workspace');
    if(typeof ResizeObserver==='function')new ResizeObserver(()=>fitEmbedded(g)).observe(header);
  }
  const index=g.__braGseaSelected||0;g.__braGseaHeader.querySelector('.bra-gsea-description').innerHTML=g.__braGseaProfileHeader||options[index].header;
}
window.BRA_gseaExportFigure=g=>{
  const kind=g?.layout?.meta?.bra_kind;if(!['gsea_profile','gsea_multi'].includes(kind))return null;const layout=cloneNested(g.layout);
  if(kind==='gsea_profile'){layout.title={...layout.title,text:g.__braGseaProfileHeader||g.layout.meta.bra_gsea_options[g.__braGseaSelected||0].header,x:.5,xanchor:'center'};layout.margin={...layout.margin,t:100};}
  else{layout.showlegend=g.__braLastAppearance?.showLegend!==false;layout.legend={orientation:'h',x:0,y:1.06,xanchor:'left',yanchor:'bottom',font:{size:10}};layout.margin={...layout.margin,t:Math.max(85,Math.ceil((g.data.filter(t=>t.meta?.bra_role==='gsea_es').length+1)/3)*25+30)};}
  return {data:cloneNested(g.data),layout};
};
function networkAppearance(g){const nodeGroups=[],seen=new Set();let edgeColor='';for(const trace of (g.data||[])){const meta=traceMeta(trace),role=String(meta.bra_role||'');if(role==='node'){const name=String(meta.bra_group||trace.name||'Network node');if(!seen.has(name)){seen.add(name);nodeGroups.push({name,color:String(trace.marker?.color||'#75b9cf')});}}else if(role==='edge'&&!edgeColor)edgeColor=String(trace.line?.color||'#52665b');}return {nodeGroups,edgeColor};}
function categoricalAppearanceGroups(g){
  const filename=String(g.layout?.meta?.bra_filename||'').replace(/ /g,'_');
  const groups=new Map(),byAxis=new Map();
  if(filename==='expression_trend_clusters_interactive.html')for(const trace of g.data||[])if(trace.name)byAxis.set(trace.yaxis||'y',String(trace.name));
  for(const trace of g.data||[]){
    const meta=traceMeta(trace),name=String(meta.bra_pca_group||meta.bra_color_group||meta.bra_module_raw||byAxis.get(trace.yaxis||'y')||(meta.bra_role==='ontology_bar'?'Pathways':'')).trim();
    if(!name||meta.bra_role==='legend_only'||meta.bra_role==='single_gene_statistic')continue;
    const computed=g._fullData?.[(g.data||[]).indexOf(trace)],raw=trace.line?.color||trace.marker?.color||computed?.line?.color||computed?.marker?.color;if(typeof raw!=='string')continue;
    trace.__braAppearanceGroup=name;
    const rgb=/^rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)/.exec(raw),color=/^#[0-9a-f]{6}$/i.test(raw)?raw:rgb?'#'+rgb.slice(1).map(value=>Number(value).toString(16).padStart(2,'0')).join(''):'#2f8f83';
    if(!groups.has(name)||trace.name)groups.set(name,{name,color});
  }
  return [...groups.values()];
}
function groupColorWithAlpha(color,original){
  const match=/^rgba\([^,]+,[^,]+,[^,]+,\s*([\d.]+)\s*\)$/.exec(String(original||''));
  return match?'rgba('+[1,3,5].map(index=>parseInt(color.slice(index,index+2),16)).join(',')+','+match[1]+')':color;
}
function sampleGroupAppearance(g){return {sampleGroups:categoricalAppearanceGroups(g)};}
function plotCapabilities(g){
  const visible=(g?.data||[]).filter(trace=>trace&&trace.visible!==false&&trace.visible!=='legendonly'),kind=String(g?.layout?.meta?.bra_kind||''),filename=decodeURIComponent(String(location.pathname||'').split('/').pop()||'').toLowerCase(),selectionInfo=rankedSelectionPlot(g)||['single_gene_expression','de_gene_rank','de_ma'].includes(kind)||/(?:single_gene_expression|de_gene_rank|ma)_interactive/.test(filename),traceLabels=visible.some(trace=>{if(traceMeta(trace).bra_role==='size_legend')return false;const saved=window.__braSpecializedLabelState?.traces?.[(g.data||[]).indexOf(trace)]||{};return String(saved.mode??trace.mode??'').split('+').includes('text')||(['pie','sunburst','treemap','funnelarea'].includes(String(trace.type||'').toLowerCase())&&String(saved.textinfo??trace.textinfo??'none')!=='none');}),annotationLabels=(g?.layout?.annotations||[]).some(item=>{const name=String(item?.name||'');return name==='BRA_RANK_SELECTION'||name.startsWith('BRA_DATA_LABEL')||item?.meta?.bra_role==='data_label';}),axisLabels=Object.keys(g?.layout||{}).some(key=>/^xaxis\d*$|^yaxis\d*$/.test(key)&&Array.isArray(g.layout[key]?.ticktext)&&g.layout[key].ticktext.length),hasX=Boolean(g.layout?.xaxis||g.layout?.scene?.xaxis),hasY=Boolean(g.layout?.yaxis||g.layout?.scene?.yaxis),axisTitles=specializedAxisTitleDefaults(g),gradientTypes=new Set(['heatmap','contour','histogram2d','histogram2dcontour','surface','mesh3d','cone','streamtube','isosurface','volume','choropleth','choroplethmap','choroplethmapbox']),numericColors=value=>{const sequence=Array.isArray(value)?value:(ArrayBuffer.isView(value)?Array.from(value):null);return Boolean(sequence?.length&&sequence.some(item=>Number.isFinite(Number(item))));},hasGradient=visible.some(trace=>gradientTypes.has(String(trace.type||'').toLowerCase())||numericColors(trace.marker?.color)||numericColors(g._fullData?.[(g.data||[]).indexOf(trace)]?.marker?.color)||Boolean(trace.marker?.coloraxis||trace.coloraxis)),gradientBlocked=/(?:^|\/)(?:ma_interactive|pca_interactive|sample_pca_3d_interactive|sample_expression_distributions_interactive|sample_dendrogram_interactive|source_of_variation_interactive|de_pvalue_histogram_interactive|single_gene_expression_interactive)\.html$/.test(filename),gridlinesBlocked=['sample_correlation','top_variable_gene_heatmap'].includes(kind)||/(?:sample[ _-]+correlation|top[ _-]+variable[ _-]+genes[ _-]+heatmap)[ _-]+interactive\.html$/.test(filename);
  const networkKinds=['network','coexpression_network','gene_term_network','enrichment_network'],structuralKinds=['enrichment_circos','enrichment_gene_term_chord','go_dag','go_cellular_component',...networkKinds],structuralFigure=structuralKinds.includes(kind)||/(?:circos|go_dag|cellular_component|network|ppi)/.test(filename),capabilities={selectionInfo,labels:rankedSelectionPlot(g)||traceLabels||annotationLabels,gridlines:!structuralFigure&&!gridlinesBlocked&&hasX&&hasY,axisTitles:!structuralFigure,axisSpacing:!structuralFigure,xTitle:axisTitles.x,yTitle:axisTitles.y,zTitle:axisTitles.z,gradientPalette:hasGradient&&!gradientBlocked,primaryColorVisible:true,primaryColorLabel:'Primary data color',secondaryColorVisible:visible.length>1,secondaryColorLabel:'Secondary data color',tertiaryColorVisible:false,tertiaryColorLabel:'Third data color',networkColorsVisible:false};
  if(categoricalAppearanceGroups(g).length||capabilities.gradientPalette)Object.assign(capabilities,{primaryColorVisible:false,secondaryColorVisible:false});
  if(kind==='de_venn')Object.assign(capabilities,{legend:true,labels:false,axisTitles:false,axisSpacing:false,gridlines:false,gradientPalette:false,primaryColorVisible:true,secondaryColorVisible:true,tertiaryColorVisible:(g.layout.meta.bra_venn_selected||[]).length===3,primaryColorLabel:'Set A color',secondaryColorLabel:'Set B color',tertiaryColorLabel:'Set C color'});
  if(kind==='single_gene_expression')Object.assign(capabilities,{primaryColorVisible:true,primaryColorLabel:'Box and replicate colour',secondaryColorVisible:false,gradientPalette:false});
  if(kind==='go_dag'){const context=visible.some(trace=>traceMeta(trace).bra_view==='context');Object.assign(capabilities,{gridlines:false,axisTitles:false,primaryColorVisible:!context,primaryColorLabel:'Line color',secondaryColorVisible:context,secondaryColorLabel:'Bar color',gradientPalette:!context});}
  else if(kind==='go_landscape'){const categories=visible.some(trace=>traceMeta(trace).bra_view==='categories');Object.assign(capabilities,{gridlines:false,primaryColorVisible:!categories,primaryColorLabel:'Bar color',secondaryColorVisible:false,gradientPalette:false});}
  else if(['enrichment_dot','enrichment_rich_factor','go_semantic_similarity'].includes(kind))Object.assign(capabilities,{gridlines:kind!=='go_semantic_similarity'&&capabilities.gridlines,primaryColorVisible:false,secondaryColorVisible:false,gradientPalette:true});
  else if(kind==='gsea_profile')Object.assign(capabilities,{selectionInfo:true,primaryColorLabel:'Enrichment score color',secondaryColorVisible:false,gradientPalette:false});
  else if(kind==='gsea_multi')Object.assign(capabilities,{selectionInfo:true,legend:true,primaryColorVisible:false,secondaryColorVisible:false,gradientPalette:false});
  else if(kind==='gsea_global_es')Object.assign(capabilities,{primaryColorLabel:'ES distribution color',secondaryColorVisible:false,gradientPalette:false});
  else if(kind==='gsea_nes_significance')Object.assign(capabilities,{secondaryYAxis:true,y2Title:axisTitles.y2,legend:true,primaryColorLabel:'Nominal P-value color',secondaryColorLabel:'FDR q-value color',gradientPalette:false});
  else if(kind==='enrichment_bar')Object.assign(capabilities,{primaryColorVisible:!categoricalAppearanceGroups(g).length,primaryColorLabel:'Enrichment bar color',secondaryColorVisible:false,tertiaryColorVisible:false,gradientPalette:false});
  else if(networkKinds.includes(kind))Object.assign(capabilities,{gridlines:false,axisTitles:false,primaryColorVisible:false,secondaryColorVisible:false,gradientPalette:false,networkColorsVisible:true});
  else if(kind==='module_trait')Object.assign(capabilities,{gridlines:false,primaryColorVisible:false,secondaryColorVisible:false,gradientPalette:true});
  else if(kind==='module_expression_heatmap')Object.assign(capabilities,{gridlines:false,primaryColorVisible:false,secondaryColorVisible:false,gradientPalette:true});
  if(['enrichment_circos','enrichment_gene_term_chord'].includes(kind))Object.assign(capabilities,{labels:true,primaryColorVisible:false,secondaryColorVisible:false,tertiaryColorVisible:false,gradientPalette:false});
  if(g.layout?.showlegend===true||g._fullLayout?.showlegend===true)capabilities.legend=true;
  return capabilities;
}
const ENRICHMENT_TERM_KINDS=new Set(['enrichment_bar','enrichment_dot','enrichment_rich_factor','enrichment_circos','enrichment_gene_term_chord','gsea_multi','multi_contrast_enrichment']);
function enrichmentTermMeta(g){const meta=g?.layout?.meta||{};return ENRICHMENT_TERM_KINDS.has(String(meta.bra_kind||''))?meta:null;}
function enrichmentTermFilename(){return decodeURIComponent(String(location.pathname||'').split('/').pop()||'').replace(/ /g,'_');}
function sendEnrichmentTermState(g){
  const meta=enrichmentTermMeta(g);if(!meta)return;const terms=Array.isArray(meta.bra_visible_terms)?meta.bra_visible_terms.map(String):[],catalog=Array.isArray(meta.bra_enrichment_term_catalog)?meta.bra_enrichment_term_catalog:[];
  if(!g.__braEnrichmentCatalogSent){send({type:'bra-enrichment-term-catalog',kind:meta.bra_kind,filename:enrichmentTermFilename(),catalog:catalog.map(({running,hit_ranks,...term})=>term),autoTerms:Array.isArray(meta.bra_auto_term_ids)?meta.bra_auto_term_ids.map(String):[],cutoff:Number(meta.bra_significance_cutoff),limit:Number(meta.bra_manual_term_limit)||20});g.__braEnrichmentCatalogSent=true;}
  send({type:'bra-visible-terms',kind:meta.bra_kind,filename:enrichmentTermFilename(),terms});
}
function enrichmentNumber(value){const number=Number(value);return value!==null&&value!==''&&Number.isFinite(number)?number:null;}
function enrichmentDisplayNumber(value){const number=enrichmentNumber(value);return number===null?'NA':number;}
function enrichmentSelectionCustom(item){return ['BRA_SELECTION',String(item.id||''),String(item.label||item.id||''),'',enrichmentNumber(item.count)||0,item.padj,item.pvalue,String(item.significance||'Not available'),item.rich_factor,item.upregulated_count,item.downregulated_count,String(item.category||item.ontology||'Other'),String(item.ontology||'Other'),item.nes];}
function wrapEnrichmentTerm(value,width=18,maxLines=3){
  const text=String(value||'').replace(/\s+/g,' ').trim();if(!text)return '';const words=[];for(const token of text.split(' ')){if(token.length<=width)words.push(token);else for(let offset=0;offset<token.length;offset+=width)words.push(token.slice(offset,offset+width));}
  const lines=[];let line='',consumed=0;for(const word of words){const next=line?line+' '+word:word;if(!line||next.length<=width){line=next;consumed++;}else{lines.push(line);if(lines.length>=maxLines){line='';break;}line=word;consumed++;}}if(line&&lines.length<maxLines)lines.push(line);if(consumed<words.length&&lines.length)lines[lines.length-1]=lines[lines.length-1].replace(/[.…]*$/,'').slice(0,Math.max(1,width-1)).trimEnd()+'…';return lines.join('<br>');
}
function enrichmentSizeLegend(rows){
  const values=rows.map(item=>Math.max(0,enrichmentNumber(item.count)||0)).filter(Number.isFinite);if(!values.length)return [];const unique=[...new Set(values)].sort((a,b)=>a-b),chosen=unique.length<=3?unique:[unique[0],unique[Math.floor((unique.length-1)/2)],unique[unique.length-1]],maximum=Math.max(...values,1),size=value=>Math.max(7,Math.min(30,7+23*Math.sqrt(Math.max(0,value)/maximum))),positions=chosen.map((_value,index)=>2*(chosen.length-1-index));
  return [{type:'scatter',mode:'markers+text',x:chosen.map(()=>0),y:positions,text:chosen.map(value=>Number.isInteger(value)?String(value):String(Number(value.toPrecision(5)))),textposition:'bottom center',cliponaxis:false,xaxis:'x2',yaxis:'y2',marker:{size:chosen.map(size),sizemode:'diameter',sizeref:1,color:'#9aa9a0',line:{width:0}},hoverinfo:'skip',showlegend:false,meta:{bra_role:'size_legend',bra_size_values:chosen}}];
}
function enrichmentRowsForSelection(g,payload){
  const meta=enrichmentTermMeta(g),catalog=Array.isArray(meta?.bra_enrichment_term_catalog)?meta.bra_enrichment_term_catalog:[],lookup=new Map(catalog.map(item=>[String(item.id||''),item])),mode=payload?.mode==='manual'?'manual':'auto',requested=(mode==='manual'?(Array.isArray(payload?.terms)?payload.terms:[]):(Array.isArray(meta?.bra_auto_term_ids)?meta.bra_auto_term_ids:[])).map(String),limit=Number(meta?.bra_manual_term_limit)||20;
  if(mode==='manual'&&requested.length>limit){send({type:'bra-enrichment-term-error',kind:meta.bra_kind,limit,count:requested.length,message:`This plot can display up to ${limit} manually selected terms. You currently selected ${requested.length}.`});return null;}
  return {mode,rows:requested.map(id=>lookup.get(id)).filter(Boolean),ids:requested.filter(id=>lookup.has(id))};
}
function enrichmentCartesianLayout(g,rows,meta,kind){
  const labels=rows.map(item=>String(item.label||item.id)),layout={...g.layout,meta:{...meta},annotations:[],height:Math.max(680,rows.reduce((sum,item)=>sum+(wrapFullChordLabel(item.label||item.id,38).split('<br>').length*17+12),145)),xaxis:{...(g.layout?.xaxis||{}),autorange:true,title:{text:kind==='enrichment_rich_factor'?'Rich factor':'−log₁₀ adjusted p-value'},domain:[0,.72]},yaxis:{...(g.layout?.yaxis||{}),title:{text:''},tickmode:'array',tickvals:labels,ticktext:labels.map(value=>wrapFullChordLabel(value,38)),categoryorder:'array',categoryarray:labels,autorange:true,domain:[.11,.995]}};
  if(kind!=='enrichment_bar'){layout.annotations.push({name:'BRA_SIZE_KEY_TITLE',text:'Number of genes',xref:'paper',yref:'paper',x:.9490,y:.955,xanchor:'center',yanchor:'bottom',showarrow:false,font:{size:12,color:'#233329'}});layout.xaxis2={domain:[.9315,.9665],range:[-.5,.5],visible:false,fixedrange:true,anchor:'y2'};layout.yaxis2={domain:[.73,.94],range:[-.85,4.75],visible:false,fixedrange:true,anchor:'x2'};}return layout;
}
function enrichmentBarFigure(g,rows,meta){
  const groups=new Map();for(const item of rows){const category=String(item.category||item.ontology||'Other');if(!groups.has(category))groups.set(category,[]);groups.get(category).push(item);}const data=[];for(const [category,items] of groups){data.push({type:'bar',orientation:'h',name:category,x:items.map(item=>enrichmentNumber(item.score)||0),y:items.map(item=>String(item.label||item.id)),marker:{color:String(items[0]?.colour||'#87968d')},customdata:items.map(enrichmentSelectionCustom),selected:{marker:{color:'#7b2cbf',opacity:1}},unselected:{marker:{opacity:.30}},hovertemplate:'<b>%{customdata[2]}</b><br>Term ID %{customdata[1]}<br>p-value %{customdata[6]}<br>Adjusted p %{customdata[5]}<br>Significance %{customdata[7]}<br>Mapped genes %{customdata[4]}<extra></extra>',meta:{bra_role:'ontology_bar',bra_color_group:category}});}const layout=enrichmentCartesianLayout(g,rows,meta,'enrichment_bar');layout.xaxis.domain=[0,.95];layout.legend={...(g.layout?.legend||{}),title:{text:'GO ontology'}};return {data,layout};
}
function enrichmentDotFigure(g,rows,meta,rich=false){
  const x=rows.map(item=>rich?(enrichmentNumber(item.rich_factor)||0):(enrichmentNumber(item.score)||0)),color=rows.map(item=>!rich&&meta.bra_dot_color==='nes'&&enrichmentNumber(item.nes)!==null?Number(item.nes):(enrichmentNumber(item.score)||0)),maximum=Math.max(...rows.map(item=>Math.max(0,enrichmentNumber(item.count)||0)),1),sizes=rows.map(item=>Math.max(7,Math.min(30,7+23*Math.sqrt(Math.max(0,enrichmentNumber(item.count)||0)/maximum)))),data=[{type:'scatter',mode:'markers',name:'Enrichment terms',showlegend:false,x,y:rows.map(item=>String(item.label||item.id)),marker:{size:sizes,color,coloraxis:'coloraxis',line:{color:'#ffffff',width:.7}},customdata:rows.map(enrichmentSelectionCustom),hovertemplate:`<b>%{customdata[2]}</b><br>Term ID %{customdata[1]}<br>${rich?'Rich factor':'−log₁₀ adjusted p'} %{x:.3g}<br>p-value %{customdata[6]}<br>Adjusted p %{customdata[5]}<br>Significance %{customdata[7]}<br>Mapped genes %{customdata[4]}<extra></extra>`,meta:{bra_role:'enrichment_dot'}}];data.push(...enrichmentSizeLegend(rows));const layout=enrichmentCartesianLayout(g,rows,meta,rich?'enrichment_rich_factor':'enrichment_dot');for(const key of Object.keys(layout))if(/^coloraxis\d+$/.test(key))delete layout[key];const finite=color.filter(Number.isFinite),minimum=finite.length?Math.min(...finite):0,maximumColor=finite.length?Math.max(...finite):1,delta=minimum===maximumColor?Math.max(Math.abs(minimum)*.01,1e-6):0,palette=g?.__braLastAppearance?.specializedColorScale||g?.layout?.coloraxis?.colorscale||'Viridis';layout.coloraxis={colorscale:palette,cmin:minimum-delta,cmax:maximumColor+delta,colorbar:{title:{text:(!rich&&meta.bra_dot_color==='nes')?'NES':'−log₁₀ adjusted p',side:'right'},x:1.0125,xanchor:'center',y:.46,yanchor:'middle',len:.48,thickness:18}};return {data,layout};
}
function enrichmentCircosFigure(g,rows,meta){
  const count=rows.length,gapAngle=0,usableArc=360,arcStart=-90,theta=rows.map((_item,index)=>arcStart+(index+.5)*usableArc/Math.max(1,count)),width=usableArc/Math.max(1,count)*.92,numbers=(key,fallback=0)=>rows.map(item=>enrichmentNumber(item[key])??fallback),rich=numbers('rich_factor'),counts=numbers('count'),up=numbers('upregulated_count'),down=numbers('downregulated_count'),score=numbers('score'),richMax=Math.max(...rich,1e-12),countMax=Math.max(...counts,1),regMax=Math.max(...up,...down,1),custom=rows.map(item=>{const values=enrichmentSelectionCustom(item);values[3]=item.genes||'';return values;}),line={color:'rgba(255,255,255,.88)',width:.7},hoverTail='<br>p-value %{customdata[6]}<br>Adjusted p %{customdata[5]}<br>Significance %{customdata[7]}<extra>Click to show members</extra>',data=[];
  data.push({type:'barpolar',theta,r:rich.map(value=>.10+.34*value/richMax),base:.18,width,marker:{color:'#6f4b8b',line},customdata:custom,hovertemplate:'<b>%{customdata[2]}</b><br>Rich factor %{customdata[8]}'+hoverTail,name:'Rich factor',meta:{bra_role:'rich_factor_track'}});
  data.push({type:'barpolar',theta,r:down.map(value=>.08+.30*value/regMax),base:.62,width,marker:{color:'#2f86d3',line},customdata:custom,hovertemplate:'<b>%{customdata[2]}</b><br>Down-regulated genes %{customdata[10]}'+hoverTail,name:'Down-regulated',meta:{bra_role:'down_track'}});
  data.push({type:'barpolar',theta,r:up.map(value=>.08+.30*value/regMax),base:1.02,width,marker:{color:'#d95f52',line},customdata:custom,hovertemplate:'<b>%{customdata[2]}</b><br>Up-regulated genes %{customdata[9]}'+hoverTail,name:'Up-regulated',meta:{bra_role:'up_track'}});
  data.push({type:'barpolar',theta,r:rows.map(()=>.27),base:1.42,width,marker:{color:score,colorscale:'Viridis',showscale:true,colorbar:{title:{text:'−log₁₀ adjusted p',side:'right'},x:1.055,xanchor:'left',y:.5,yanchor:'middle',len:.42,thickness:16},line},customdata:custom,hovertemplate:'<b>%{customdata[2]}</b>'+hoverTail,name:'Significance',showlegend:false,meta:{bra_role:'significance_track'}});
  data.push({type:'barpolar',theta,r:counts.map(value=>.10+.40*value/countMax),base:1.79,width,marker:{color:'#d6a33d',line},customdata:custom,hovertemplate:'<b>%{customdata[2]}</b><br>Number of genes %{customdata[4]}'+hoverTail,name:'Gene count',meta:{bra_role:'count_track'}});
  const ontologyCategories=rows.map(item=>String(item.category||item.ontology||'Other'));data.push({type:'barpolar',theta,r:rows.map(()=>.22),base:2.39,width,marker:{color:rows.map(item=>String(item.colour||'#87968d')),line},customdata:custom,hovertemplate:'<b>%{customdata[2]}</b><br>%{customdata[11]}'+hoverTail,name:'Ontology',showlegend:false,meta:{bra_role:'ontology_track',bra_ontology_categories:ontologyCategories}});
  const categories=[...new Map(rows.map(item=>[String(item.category||item.ontology||'Other'),String(item.colour||'#87968d')])).entries()];for(const [category,colour] of categories)data.push({type:'scatterpolar',theta:[null],r:[null],mode:'markers',marker:{size:10,color:colour},name:category,hoverinfo:'skip',showlegend:true,meta:{bra_role:'legend_only',bra_ontology_category:category}});
  const key=circosLayerKey(rows);data.push(...key.data);
  data.forEach(trace=>{trace.showlegend=false;});
  const shapes=(g.layout?.shapes||[]).filter(shape=>!String(shape.name||'').startsWith('BRA_CIRCOS_TRACK_LEADER_'));
  const layout={...g.layout,meta:{...meta,bra_circos_label_terms:rows.map(item=>String(item.id||'')),bra_circos_gap_angle:gapAngle,bra_circos_arc_start:arcStart,bra_circos_usable_arc:usableArc,bra_circos_layer_key:true},annotations:key.annotations,shapes,showlegend:false,dragmode:false,margin:{...(g.layout?.margin||{}),t:22,b:40},polar:{domain:{x:[.07,.93],y:[.10,.73]},radialaxis:{visible:false,range:[0,2.7],showgrid:false},angularaxis:{visible:false,direction:'clockwise',rotation:0,showgrid:false}},polar2:key.polar,xaxis:{visible:false,domain:[0,1],range:[0,1],fixedrange:true},yaxis:{visible:false,domain:[0,1],range:[0,1],fixedrange:true},height:820};delete layout.meta.bra_circos_track_radii;return {data,layout};
}
function circosLayerKey(rows=[]){
  const categories=[...new Map(rows.map(row=>[String(row.category||row.ontology||'Other'),String(row.colour||'#87968d')])).values()],viridis=['#440154','#482878','#3e4989','#31688e','#26828e','#1f9e89','#35b779','#6ece58','#b5de2b','#fde725'];
  const layers=[['Ontology / category',2.46,.22,categories.length?categories:['#87968d']],['Gene count',1.85,.50,['#d6a33d']],['Enrichment significance · Viridis',1.495,.27,viridis],['Differential expression · up',.97,.38,['#d95f52']],['Differential expression · down',.50,.38,['#2f86d3']],['Rich factor',0,.44,['#6f4b8b']]];
return {data:layers.map(([name,base,r,colors])=>({type:'barpolar',subplot:'polar2',theta:colors.map((_color,i)=>90+(i+.5)*180/colors.length),r:colors.map(()=>r),base,width:180/colors.length,marker:{color:colors,line:{width:0}},opacity:0,name,hoverinfo:'skip',showlegend:false,meta:{bra_role:'circos_layer_key'}})),annotations:layers.map(([text,_base,_r],i)=>({name:'BRA_CIRCOS_KEY_'+i,text,xref:'paper',yref:'paper',x:.39,y:.97-.020*i,showarrow:false,captureevents:false,xanchor:'left',yanchor:'middle',font:{size:10,color:'#34483c'}})),polar:{domain:{x:[.02,.20],y:[.74,1]},sector:[90,270],radialaxis:{visible:false,range:[0,2.7],showgrid:false},angularaxis:{visible:false,direction:'counterclockwise',rotation:0,showgrid:false}}};
}
function alignGseaProfileTitles(g){
  if(g?.layout?.meta?.bra_kind!=='gsea_profile'||g.__braGseaTitlesPending)return;g.__braGseaTitlesPending=true;
  requestAnimationFrame(()=>{g.__braGseaTitlesPending=false;const titles=['yaxis','yaxis2','yaxis3'].map((axis,index)=>{const node=g.querySelector('text.y'+(index?index+1:'')+'title'),rect=node?.getBoundingClientRect();return {axis,x:rect?.width?rect.x+rect.width/2:null};}).filter(item=>Number.isFinite(item.x));if(titles.length<2)return;const left=Math.min(...titles.map(item=>item.x)),update={};for(const item of titles){const offset=item.x-left;if(offset>.6)update[item.axis+'.title.standoff']=(Number(g.layout[item.axis]?.title?.standoff)||0)+offset;}if(Object.keys(update).length)Promise.resolve(Plotly.relayout(g,update)).catch(()=>{});});
}
function scheduleCircosTermLabels(g){
  if(g?.layout?.meta?.bra_kind!=='enrichment_circos'||g.__braCircosLabelsPending)return;g.__braCircosLabelsPending=true;
requestAnimationFrame(()=>{g.__braCircosLabelsPending=false;const shown=g.__braLastAppearance?.showLabels!==false,meta=g.layout.meta,lookup=new Map((meta.bra_enrichment_term_catalog||[]).map(row=>[String(row.id),row])),rows=(meta.bra_visible_terms||[]).map(id=>lookup.get(String(id))).filter(Boolean),domain={x:shown?[.07,.93]:[.04,.96],y:[.10,.73]},annotations=(g.layout.annotations||[]).filter(a=>!String(a.name||'').startsWith('BRA_CIRCOS_TERM_')),shapes=(g.layout.shapes||[]).filter(s=>!/^BRA_CIRCOS_(TERM_LEADER|KEY_LEADER|KEY_EDGE|KEY_ARC)_/.test(String(s.name||'')));
    const size=g._fullLayout?._size||{},height=Math.max(1,Number(size.h)||540),width=Math.max(1,Number(size.w)||760),radius=Math.min(width*(domain.x[1]-domain.x[0])/2,height*(domain.y[1]-domain.y[0])/2),font=Math.max(7,Math.min(10,2*Math.PI*radius/Math.max(1,rows.length)/10)),labelWidth=Math.max(10,Math.min(18,Math.floor(2*Math.PI*radius/Math.max(1,rows.length)/(font*.57))));
    if(shown)rows.forEach((row,index)=>{const angle=-90+(index+.5)*360/Math.max(1,rows.length),radians=angle*Math.PI/180,text=wrapEnrichmentTerm(row.id+' · '+row.label,labelWidth,4),labelRadius=radius*2.61/2.7+text.split('<br>').length*font*.6+3;let rotation=((angle+270)%360)-180;if(rotation>90)rotation-=180;if(rotation< -90)rotation+=180;annotations.push({name:'BRA_CIRCOS_TERM_'+row.id,text,xref:'paper',yref:'paper',x:(domain.x[0]+domain.x[1])/2+labelRadius*Math.cos(radians)/width,y:(domain.y[0]+domain.y[1])/2-labelRadius*Math.sin(radians)/height,textangle:rotation,xanchor:'center',yanchor:'middle',align:'center',showarrow:false,captureevents:true,font:{size:font,color:'#34483c'}});});
    const keySpec=circosLayerKey(rows),keyDomain=keySpec.polar.domain,key=g._fullLayout?.polar2?._subplot,keyRadius=key&&Number.isFinite(key.radius)?key.radius:Math.min(width*.18,height*.26/2),cx=key&&Number.isFinite(key.cx)?(key.cx-(Number(size.l)||0))/width:keyDomain.x[1],cy=key&&Number.isFinite(key.cy)?1-(key.cy-(Number(size.t)||0))/height:.87;
    // Paper shapes can enter the margin and align with the frame title's 11px inset; polar domains cannot.
    const keyX=(11-(Number(size.l)||0)+keyRadius*Math.max(...keySpec.data.map(layer=>layer.base+layer.r[0]))/2.7)/width,shift=keyX-cx,xy=(r,a)=>[keyX+r*Math.cos(a)/width,cy+r*Math.sin(a)/height];
    const arc=(r,start,end)=>{let path='';const steps=Math.ceil(Math.abs(end-start)/(Math.PI/2));for(let i=0;i<steps;i++){const a=start+(end-start)*i/steps,b=start+(end-start)*(i+1)/steps,k=4/3*Math.tan((b-a)/4),p=xy(r,a),q=xy(r,b);path+=` C ${p[0]-k*r*Math.sin(a)/width},${p[1]+k*r*Math.cos(a)/height} ${q[0]+k*r*Math.sin(b)/width},${q[1]-k*r*Math.cos(b)/height} ${q}`;}return path;};
    annotations.forEach(annotation=>{const match=String(annotation.name||'').match(/^BRA_CIRCOS_KEY_(\d+)$/),layer=match&&keySpec.data[Number(match[1])];if(!layer)return;const base=layer.base,thickness=layer.r[0],colors=layer.marker.color,y0=cy+keyRadius*base/2.7/height,y1=cy+keyRadius*(base+thickness)/2.7/height,end=Math.max(cx+.12,.35)+shift;colors.forEach((color,index)=>{const start=Math.PI/2+index*Math.PI/colors.length,stop=Math.PI/2+(index+1)*Math.PI/colors.length,outer=keyRadius*(base+thickness)/2.7,inner=keyRadius*base/2.7;shapes.push({name:'BRA_CIRCOS_KEY_ARC_'+match[1]+'_'+index,type:'path',xref:'paper',yref:'paper',path:`M ${xy(outer,start)}${arc(outer,start,stop)} L ${xy(inner,stop)}${arc(inner,stop,start)} Z`,fillcolor:color,line:{width:0},layer:'above'},{name:'BRA_CIRCOS_KEY_EDGE_'+match[1]+'_'+index,type:'rect',xref:'paper',yref:'paper',x0:keyX+(end-keyX)*index/colors.length,x1:keyX+(end-keyX)*(index+1)/colors.length,y0,y1,fillcolor:color,line:{width:0},layer:'above'});});annotation.x=end+.04;annotation.y=(y0+y1)/2;annotation.font={...(annotation.font||{}),size:Math.min(11,keyRadius*.30/2.7)};});
    const signature=JSON.stringify([domain,annotations,shapes]);if(g.__braCircosLabelSignature===signature)return;g.__braCircosLabelSignature=signature;Promise.resolve(Plotly.relayout(g,{'polar.domain.x':domain.x,'polar.domain.y':domain.y,'polar2.domain.x':keyDomain.x,'polar2.domain.y':keyDomain.y,'polar2.sector':[90,270],annotations,shapes})).catch(()=>{});
  });
}
function wrapFullChordLabel(value,width=22){const text=String(value||'').replace(/\s+/g,' ').trim();if(!text)return '';const words=text.split(' '),lines=[];let line='';for(const word of words){const next=line?line+' '+word:word;if(!line||next.length<=width)line=next;else{lines.push(line);line=word;}}if(line)lines.push(line);return lines.join('<br>');}
function chordLabelLane(items,minimum=-1.14,maximum=1.14){
  const gap=.008,placed=(items||[]).map(item=>({...item,half:.035+.028*Math.max(0,Number(item.lines||1)-1)})).sort((a,b)=>a.sourceY-b.sourceY);if(!placed.length)return new Map();placed[0].y=Math.max(placed[0].sourceY,minimum+placed[0].half);for(let index=1;index<placed.length;index++){const previous=placed[index-1];placed[index].y=Math.max(placed[index].sourceY,previous.y+previous.half+gap+placed[index].half);}const overflow=placed[placed.length-1].y+placed[placed.length-1].half-maximum;if(overflow>0)placed.forEach(item=>{item.y-=overflow;});for(let index=placed.length-2;index>=0;index--){const next=placed[index+1],limit=next.y-next.half-gap-placed[index].half;placed[index].y=Math.min(placed[index].y,limit);}const underflow=minimum-(placed[0].y-placed[0].half);if(underflow>0)placed.forEach(item=>{item.y+=underflow;});return new Map(placed.map(item=>[String(item.key),item.y]));
}
function chordLabelLaneExtent(items){const gap=.008,total=(items||[]).reduce((sum,item)=>sum+2*(.035+.028*Math.max(0,Number(item.lines||1)-1)),0)+gap*Math.max(0,(items||[]).length-1);return Math.max(1.14,total/2);}
function enrichmentChordFigure(g,rows,meta){
  const normalizeGenes=value=>[...new Set((Array.isArray(value)?value:String(value||'').split(/[\/,;|\s]+/)).map(item=>String(item||'').trim()).filter(Boolean))],terms=(rows||[]).map(item=>({...item,genes:normalizeGenes(item.genes)})).filter(item=>String(item.id||'')&&item.genes.length),frequency=new Map();for(const item of terms)for(const gene of item.genes)frequency.set(gene,(frequency.get(gene)||0)+1);const geneLimit=Math.max(1,Number(meta?.bra_chord_gene_limit)||26),rankedGenes=[...frequency].sort((a,b)=>b[1]-a[1]||a[0].localeCompare(b[0],undefined,{numeric:true,sensitivity:'base'})).map(item=>item[0]),rank=new Map(rankedGenes.map((gene,index)=>[gene,index])),representatives=new Set(terms.map(item=>item.genes.reduce((best,gene)=>rank.get(gene)<rank.get(best)?gene:best))),genes=[...new Set([...representatives,...rankedGenes])].slice(0,Math.max(geneLimit,representatives.size)),geneSet=new Set(genes),visibleTerms=terms.filter(item=>item.genes.some(gene=>geneSet.has(gene))),angleList=(count,start,end)=>count<=1?[(start+end)/2]:Array.from({length:count},(_item,index)=>start+(end-start)*index/(count-1)),termAngles=angleList(visibleTerms.length,100,260),geneAngles=angleList(genes.length,-80,80),termAngle=new Map(visibleTerms.map((item,index)=>[String(item.id),termAngles[index]])),geneAngle=new Map(genes.map((gene,index)=>[gene,geneAngles[index]])),termSpan=Math.min(14,132/Math.max(1,visibleTerms.length)),geneSpan=Math.min(10,132/Math.max(1,genes.length)),colourByGene=new Map(genes.map(gene=>[gene,chordGeneColor(gene,'Plotly')])),arc=(angle,span,radius=CHORD_RADIUS,points=20)=>{const x=[],y=[];for(let index=0;index<points;index++){const current=angle-span/2+span*index/Math.max(1,points-1),radians=current*Math.PI/180;x.push(radius*Math.cos(radians));y.push(radius*Math.sin(radians));}return {x,y};},data=[],relationships=[],linkedByGene=new Map(genes.map(gene=>[gene,[]]));for(const item of visibleTerms)for(const gene of item.genes)if(geneSet.has(gene))linkedByGene.get(gene).push(item);
  for(const gene of genes){const linked=linkedByGene.get(gene)||[],gx=CHORD_RADIUS*Math.cos(geneAngle.get(gene)*Math.PI/180),gy=CHORD_RADIUS*Math.sin(geneAngle.get(gene)*Math.PI/180),x=[],y=[];for(const item of linked){const ta=termAngle.get(String(item.id)),tx=CHORD_TERM_LINK_RADIUS*Math.cos(ta*Math.PI/180),ty=CHORD_TERM_LINK_RADIUS*Math.sin(ta*Math.PI/180);for(let index=0;index<24;index++){const t=index/23,one=1-t;x.push(one**3*gx+3*one**2*t*(gx*.28)+3*one*t**2*(tx*.28)+t**3*tx);y.push(one**3*gy+3*one**2*t*(gy*.28)+3*one*t**2*(ty*.28)+t**3*ty);}x.push(null);y.push(null);relationships.push([String(item.id),gene,ta,geneAngle.get(gene)]);}if(x.length)data.push({type:'scattergl',x,y,mode:'lines',line:{color:colourByGene.get(gene),width:2.4},opacity:.42,hoverinfo:'skip',showlegend:false,meta:{bra_role:'chord_gene_links',bra_gene:gene,bra_terms:linked.map(item=>String(item.id))}});}
  for(const item of visibleTerms){const shape=arc(termAngle.get(String(item.id)),termSpan),custom=enrichmentSelectionCustom({...item,count:item.genes.length});custom[3]=item.genes.join('/');data.push({type:'scatter',x:shape.x,y:shape.y,mode:'lines',line:{color:'#34483c',width:14},customdata:shape.x.map(()=>custom),hovertemplate:'<b>%{customdata[2]}</b><br>%{customdata[1]}<br>Adjusted p %{customdata[5]}<br>Genes %{customdata[4]}<extra>Click to show members</extra>',showlegend:false,meta:{bra_role:'chord_term_sector',bra_term:String(item.id)}});}
  for(const gene of genes){const shape=arc(geneAngle.get(gene),geneSpan),linked=linkedByGene.get(gene)||[],custom=['BRA_SELECTION',`gene:${gene}`,gene,gene,linked.map(item=>String(item.id)).join('/'),linked.length];data.push({type:'scatter',x:shape.x,y:shape.y,mode:'lines',line:{color:colourByGene.get(gene),width:14},customdata:shape.x.map(()=>custom),hovertemplate:'<b>%{customdata[2]}</b><br>Linked terms %{customdata[5]}<extra>Click to inspect this gene</extra>',showlegend:false,meta:{bra_role:'chord_gene_sector',bra_gene:gene}});}
  data.push({type:'scattergl',x:[],y:[],mode:'lines',line:{color:'#7b2cbf',width:4.2},opacity:0,hoverinfo:'skip',showlegend:false,meta:{bra_role:'chord_selection_overlay'}});
  const annotations=[],termLabels=visibleTerms.map(item=>{const text=wrapFullChordLabel(item.label||item.id,30),angle=termAngle.get(String(item.id)),radians=angle*Math.PI/180;return {key:String(item.id),text,sourceX:CHORD_LABEL_RADIUS*Math.cos(radians),sourceY:CHORD_LABEL_RADIUS*Math.sin(radians),lines:Math.max(1,text.split('<br>').length)};}),geneLabels=genes.map(gene=>{const angle=geneAngle.get(gene),radians=angle*Math.PI/180;return {key:gene,text:gene,sourceX:CHORD_LABEL_RADIUS*Math.cos(radians),sourceY:CHORD_LABEL_RADIUS*Math.sin(radians),lines:1};}),laneExtent=Math.max(chordLabelLaneExtent(termLabels),chordLabelLaneExtent(geneLabels)),termY=chordLabelLane(termLabels,-laneExtent,laneExtent),geneY=chordLabelLane(geneLabels,-laneExtent,laneExtent),leaderX=[],leaderY=[];for(const label of termLabels){const y=termY.get(label.key);leaderX.push(label.sourceX,-1.20,-1.26,null);leaderY.push(label.sourceY,y,y,null);annotations.push({name:`BRA_CHORD_TERM_LABEL::${label.key}`,xref:'x',yref:'y',x:-1.29,y,text:label.text,showarrow:false,textangle:0,xanchor:'right',yanchor:'middle',align:'right',font:{size:7.5,color:'#34483c'}});}for(const label of geneLabels){const y=geneY.get(label.key);leaderX.push(label.sourceX,1.20,1.26,null);leaderY.push(label.sourceY,y,y,null);annotations.push({name:`BRA_CHORD_GENE_LABEL::${label.key}`,xref:'x',yref:'y',x:1.29,y,text:label.text,showarrow:false,textangle:0,xanchor:'left',yanchor:'middle',align:'left',font:{size:7.5,color:'#34483c'}});}data.push({type:'scattergl',x:leaderX,y:leaderY,mode:'lines',line:{color:'rgba(69,83,75,.62)',width:1},hoverinfo:'skip',showlegend:false,meta:{bra_role:'chord_label_leaders'}});
  const allGenes=[...frequency.keys()],bounded=visibleTerms.length<terms.length||genes.length<allGenes.length,note=!visibleTerms.length?'No selected terms contain member genes for this chord view.':bounded?`Displayed subset: ${visibleTerms.length} selected terms and ${genes.length} of ${allGenes.length} member genes.`:`All ${visibleTerms.length} selected terms and ${genes.length} member genes fit the relationship view.`;annotations.push({name:'BRA_CHORD_NOTE',xref:'paper',yref:'paper',x:.5,y:-.04,text:note,showarrow:false,font:{size:10,color:'#516459'}});const nextMeta={...meta,bra_visible_terms:visibleTerms.map(item=>String(item.id)),bra_chord_relationships:relationships,bra_bounded_note:note};return {data,layout:{...g.layout,title:{text:''},meta:nextMeta,xaxis:{visible:false,range:[-1.58,1.58],scaleanchor:'y',scaleratio:1,fixedrange:false},yaxis:{visible:false,range:[-laneExtent-.12,laneExtent+.12],fixedrange:false},annotations,hovermode:'closest',showlegend:false,height:860,margin:{l:28,r:28,t:24,b:52}}};
}
async function applyEnrichmentTermSelection(g,payload){
  const meta=enrichmentTermMeta(g),selection=enrichmentRowsForSelection(g,payload);if(!meta||!selection)return false;const revision=g.__braEnrichmentRevision=(g.__braEnrichmentRevision||0)+1,appearance=g.__braLastAppearance||window.__braLastAppearance,nextMeta={...meta,bra_visible_terms:selection.ids,bra_term_selection_mode:selection.mode};
  try{let figure;if(meta.bra_kind==='enrichment_bar')figure=enrichmentBarFigure(g,selection.rows,nextMeta);else if(meta.bra_kind==='enrichment_dot')figure=enrichmentDotFigure(g,selection.rows,nextMeta,false);else if(meta.bra_kind==='enrichment_rich_factor')figure=enrichmentDotFigure(g,selection.rows,nextMeta,true);else if(meta.bra_kind==='enrichment_gene_term_chord')figure=enrichmentChordFigure(g,selection.rows,nextMeta);else if(meta.bra_kind==='multi_contrast_enrichment')figure=multiEnrichmentFigure(g,selection.rows,nextMeta);else if(meta.bra_kind==='gsea_multi')figure=await gseaMultiFigure(g,selection.rows,nextMeta);else figure=enrichmentCircosFigure(g,selection.rows,nextMeta);if(revision!==g.__braEnrichmentRevision)return false;await Promise.resolve(Plotly.react(g,figure.data,figure.layout,g._context||{}));g.__braSelectionTraceCache=null;g.__braCircosSelectionVisual=null;g.__braChordSelectionVisual=null;g.__braChordActiveSelection=null;window.__braSpecializedPlotColorState={traces:{},coloraxes:{},groupIndices:{}};window.__braSpecializedLabelState={traces:{},axes:{},annotations:{}};if(meta.bra_kind==='gsea_multi'&&window.__braSpecializedAxisSpacingState?.yTickText)delete window.__braSpecializedAxisSpacingState.yTickText.yaxis2;if(appearance)applyAppearance(g,appearance);formatPopupFieldTemplates(g);sendEnrichmentTermState(g);queueFigureSnapshot(g);safeResize(g);return true;}catch(error){send({type:'bra-enrichment-term-error',kind:meta.bra_kind,message:`The selected enrichment terms could not be drawn: ${error?.message||error}`});return false;}
}
const gseaCurveCache=new Map(),gseaCurveLoads=new Map();
async function verifyGseaCurve(values,length,digest){
  if(!Array.isArray(values)||values.length!==length||!values.every(value=>typeof value==='number'&&Number.isFinite(value)))throw new Error('Invalid cached native GSEA curve');
  if(!/^[a-f0-9]{64}$/.test(String(digest||'')))throw new Error('GSEA curve has no numerical integrity evidence; regenerate this plot from its saved results');
  if(!globalThis.crypto?.subtle)throw new Error('This browser cannot verify cached GSEA curves; open this report in a current browser');
  const buffer=new ArrayBuffer(values.length*8),view=new DataView(buffer);values.forEach((value,index)=>view.setFloat64(index*8,value,true));
  const actual=Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256',buffer)),value=>value.toString(16).padStart(2,'0')).join('');
  if(actual!==digest)throw new Error('Cached GSEA curve failed numerical integrity verification');
  return values;
}
window.BRA_gseaCurveLoaded=(key,values)=>{
  const request=gseaCurveLoads.get(key);if(!request||request.received)return;request.received=true;
  verifyGseaCurve(values,request.length,request.digest).then(verified=>{
    gseaCurveCache.set(request.cacheKey,verified);while(gseaCurveCache.size>20)gseaCurveCache.delete(gseaCurveCache.keys().next().value);
    request.resolve(verified);
  },request.reject);
};
function loadGseaCurve(term,length){
  if(!Number.isSafeInteger(length)||length<0)return Promise.reject(new Error('Invalid GSEA rank length'));
  if(Array.isArray(term.running))return term.running.length===length&&term.running.every(value=>typeof value==='number'&&Number.isFinite(value))?Promise.resolve(term.running):Promise.reject(new Error('Invalid native GSEA curve'));
  const file=String(term.running_asset||'');let match;try{match=/^[^/\\:\x00-\x1f?#]+\.assets\/([a-f0-9]{64})\.js$/.exec(decodeURIComponent(file.split(/[?#]/,1)[0]));}catch(_error){}
  if(!match)return Promise.reject(new Error('Missing or unsafe local GSEA curve asset'));
  const key=match[1],digest=String(term.running_sha256||'');
  if(!/^[a-f0-9]{64}$/.test(digest)||term.running_length!==length)return Promise.reject(new Error('Missing or inconsistent GSEA curve integrity evidence; regenerate this plot from its saved results'));
  const cacheKey=key+':'+digest+':'+length;
  if(gseaCurveCache.has(cacheKey))return Promise.resolve(gseaCurveCache.get(cacheKey));
  if(gseaCurveLoads.has(key)){const pending=gseaCurveLoads.get(key);return pending.cacheKey===cacheKey?pending.promise:Promise.reject(new Error('Conflicting GSEA curve integrity evidence'));}
  const request={length,digest,cacheKey,received:false};
  let resolve,reject;request.promise=new Promise((yes,no)=>{resolve=yes;reject=no;});request.resolve=resolve;request.reject=reject;
  const script=document.createElement('script');script.src=file;
  const cleanup=()=>{if(gseaCurveLoads.get(key)===request)gseaCurveLoads.delete(key);script.remove();};
  script.onload=()=>{if(!request.received)reject(new Error('Cached GSEA curve did not provide its native values'));};
  script.onerror=()=>{reject(new Error('Could not load cached GSEA curve; keep the HTML and its .assets folder together'));};
  request.promise.then(cleanup,cleanup);gseaCurveLoads.set(key,request);document.head.append(script);return request.promise;
}
async function gseaMultiFigure(g,rows,meta){
  const curves=await Promise.all(rows.map(term=>loadGseaCurve(term,meta.bra_gsea_ranks.length)));
  const templates=g.__braGseaTemplates||(g.__braGseaTemplates=g.data||[]),es=templates.find(t=>t.meta?.bra_role==='gsea_es'),hits=templates.find(t=>t.meta?.bra_role==='gsea_hits'),rank=templates.find(t=>t.meta?.bra_role==='gsea_rank_metric'),data=[];
  const saved=g.__braGseaColors||(g.__braGseaColors=Object.fromEntries(templates.filter(t=>t.meta?.bra_role==='gsea_es'&&t.meta.bra_selection).map(t=>[t.meta.bra_selection[1],t.line?.color]))),colors=new Map(),used=new Set();rows.forEach(term=>{if(saved[term.id]&&!used.has(saved[term.id])){colors.set(term.id,saved[term.id]);used.add(saved[term.id]);}});rows.forEach(term=>{if(!colors.has(term.id)){const color=meta.bra_gsea_palette.find(value=>!used.has(value));colors.set(term.id,color);used.add(color);saved[term.id]=color;}});
  rows.forEach((term,index)=>{const payload=['BRA_SELECTION',term.id,term.label,term.genes,term.es,term.nes,term.pvalue,term.padj,term.count,term.leading_edge],color=colors.get(term.id);data.push({...es,x:[0,...meta.bra_gsea_ranks],y:[0,...curves[index]],name:term.id+' · '+term.label,line:{...es?.line,color},visible:true,meta:{bra_role:'gsea_es',bra_selection:payload},customdata:meta.bra_gsea_ranks.map(()=>['BRA_SELECTION',term.id,term.label,'']).concat([['BRA_SELECTION',term.id,term.label,'']]),hovertemplate:`Rank %{x}<br>Running ES %{y:.6g}<br>Native ES ${term.es}<br>NES ${term.nes}<br>p ${term.pvalue}<br>FDR ${term.padj}<extra>%{customdata[1]}</extra>`});data.push({...hits,x:term.hit_ranks,y:term.hit_ranks.map(()=>index+1),marker:{...hits?.marker,color,line:{...hits?.marker?.line,color}},visible:true,meta:{bra_role:'gsea_hits',bra_selection:payload},customdata:term.genes.split('/').map(gene=>['BRA_SELECTION',term.id,term.label,gene])});});
  if(rank)data.push(rank);return {data,layout:{...g.layout,meta,showlegend:false,yaxis2:{...g.layout.yaxis2,tickvals:rows.map((_term,index)=>index+1),ticktext:rows.map(term=>`<span style="color:${colors.get(term.id)}">${term.id}</span>`),range:[0,rows.length+1]}}};
}
function bindCellLabelDrag(g){
  if(g?.layout?.meta?.bra_kind!=='go_cellular_component')return;
  const mark=()=>{const groups=[...(g.querySelectorAll?.('.infolayer .annotation')||[])],annotations=Array.isArray(g.layout?.annotations)?g.layout.annotations:[];groups.forEach((group,index)=>{group.classList.toggle('bra-cell-label-draggable',String(annotations[index]?.name||'').startsWith('BRA_CELL::'));});};
  mark();if(g.__braCellLabelDragBound)return;g.__braCellLabelDragBound=true;g.on('plotly_afterplot',mark);
  g.addEventListener('pointerdown',event=>{
    if(event.button!==0||event.target?.closest?.('.modebar'))return;const group=event.target?.closest?.('.infolayer .annotation');if(!group)return;const groups=[...(g.querySelectorAll?.('.infolayer .annotation')||[])],index=groups.indexOf(group),annotation=g.layout?.annotations?.[index];if(index<0||!String(annotation?.name||'').startsWith('BRA_CELL::'))return;
    const movableX=Number(annotation.showarrow?annotation.ax:annotation.x),movableY=Number(annotation.showarrow?annotation.ay:annotation.y),start={id:event.pointerId,index,x:event.clientX,y:event.clientY,valueX:movableX,valueY:movableY,moved:false,showarrow:Boolean(annotation.showarrow)};if(!Number.isFinite(movableX)||!Number.isFinite(movableY))return;g.__braCellLabelDrag=start;event.preventDefault();event.stopPropagation();
    const move=moveEvent=>{const drag=g.__braCellLabelDrag;if(!drag||moveEvent.pointerId!==drag.id)return;const xr=numericRange(g?._fullLayout?.xaxis),yr=numericRange(g?._fullLayout?.yaxis),xLength=Math.max(1,Number(g?._fullLayout?.xaxis?._length)||Number(g?._fullLayout?._size?.w)||1),yLength=Math.max(1,Number(g?._fullLayout?.yaxis?._length)||Number(g?._fullLayout?._size?.h)||1);if(!xr||!yr)return;const dx=moveEvent.clientX-drag.x,dy=moveEvent.clientY-drag.y;if(Math.hypot(dx,dy)>3)drag.moved=true;const nextX=drag.valueX+dx*(xr[1]-xr[0])/xLength,nextY=drag.valueY-dy*(yr[1]-yr[0])/yLength,prefix=`annotations[${drag.index}]`,update=drag.showarrow?{[prefix+'.ax']:nextX,[prefix+'.ay']:nextY}:{[prefix+'.x']:nextX,[prefix+'.y']:nextY};try{Plotly.relayout(g,update);}catch(_err){}moveEvent.preventDefault();moveEvent.stopPropagation();};
    const stop=upEvent=>{const drag=g.__braCellLabelDrag;if(!drag||upEvent.pointerId!==drag.id)return;window.removeEventListener('pointermove',move,true);window.removeEventListener('pointerup',stop,true);window.removeEventListener('pointercancel',stop,true);g.__braCellLabelDrag=null;if(!drag.moved){const selections=g.layout?.meta?.bra_annotation_selections,payload=Array.isArray(selections)?parseSelection(selections[drag.index]):null;if(payload){g.__braCellClickHandledUntil=Date.now()+300;selectPlotPayload(g,payload);}}upEvent.preventDefault();upEvent.stopPropagation();};
    window.addEventListener('pointermove',move,true);window.addEventListener('pointerup',stop,true);window.addEventListener('pointercancel',stop,true);
  },true);
}
function clampSelectionInfoPanel(g){
  if(!g||g.__braPanelClampPending||g.__braPanelClampApplying)return;g.__braPanelClampPending=true;
  requestAnimationFrame(()=>{
    g.__braPanelClampPending=false;
    const index=(g.layout?.annotations||[]).findIndex(annotation=>annotation.name==='BRA_SELECTION_INFO_PANEL');if(index<0)return;
    const node=g.querySelector('.annotation[data-index="'+index+'"]');if(!node)return;
    const panel=node.getBoundingClientRect(),bounds=g.getBoundingClientRect(),size=g._fullLayout?._size;if(!size?.w||!size?.h)return;
    const left=Math.max(0,bounds.left)+8,right=Math.min(innerWidth,bounds.right)-8,top=Math.max(0,bounds.top)+8,bottom=Math.min(innerHeight,bounds.bottom)-8;
    const dx=panel.left<left?left-panel.left:panel.right>right?right-panel.right:0,dy=panel.top<top?top-panel.top:panel.bottom>bottom?bottom-panel.bottom:0;
    if(Math.abs(dx)<1&&Math.abs(dy)<1)return;
    const annotation=g.layout.annotations[index],x=Number(annotation.x)+dx/size.w,y=Number(annotation.y)-dy/size.h;
    g.__braSelectionPanelPosition={x,y};g.__braPanelClampApplying=true;
    Promise.resolve(Plotly.relayout(g,{['annotations['+index+'].x']:x,['annotations['+index+'].y']:y})).catch(()=>{}).finally(()=>{g.__braPanelClampApplying=false;});
  });
}
function bindHeatmapGeneLabels(g){
  if(!g?.data?.some(trace=>trace.type==='heatmap'&&traceHasSelections(trace)))return;
  g.querySelectorAll('.ytick text,.y2tick text').forEach(text=>{text.style.pointerEvents='all';text.style.cursor='pointer';text.setAttribute('role','button');text.setAttribute('tabindex','0');});
  if(g.__braHeatmapLabelsBound)return;g.__braHeatmapLabelsBound=true;
  const select=event=>{
    if(event.type==='keydown'&&!['Enter',' '].includes(event.key))return;
    const text=event.target?.closest?.('.ytick text,.y2tick text');if(!text)return;
    const axis=text.closest('.y2tick')?'y2':'y',value=text.parentNode.__data__?.x,label=text.textContent.replace(/\s+/g,'');
    for(let curve=0;curve<g.data.length;curve++){
      const trace=g.data[curve];if(trace.type!=='heatmap'||(trace.yaxis||'y')!==axis)continue;
      const ys=g._fullData?.[curve]?.y||trace.y||[],row=Array.from(ys).findIndex(y=>String(y)===String(value)||String(y).replace(/<[^>]*>|\s+/g,'')===label);
      const custom=trace.customdata?.[row]?.find(cell=>parseSelection(cell)),payload=parseSelection(custom);if(!payload?.genes?.length)continue;
      g.__braLastDataClickAt=Date.now();selectPlotPayload(g,payload);event.preventDefault();event.stopPropagation();return;
    }
  };
  g.addEventListener('click',select);g.addEventListener('keydown',select);
}
function markSelectionInfoAnnotations(g){
  clampSelectionInfoPanel(g);bindHeatmapGeneLabels(g);
  const groups=[...(g?.querySelectorAll?.('.infolayer .annotation')||[])],annotations=Array.isArray(g?.layout?.annotations)?g.layout.annotations:[];
  groups.forEach((group,index)=>{const name=String(annotations[index]?.name||'');group.classList.toggle('bra-size-key-title',name==='BRA_SIZE_KEY_TITLE');group.classList.toggle('bra-fc-corner',name.startsWith('BRA_FC_QUADRANT_'));group.classList.toggle('bra-fc-guide-label',name.startsWith('BRA_FC_GUIDE_LABEL_'));group.style.setProperty('--bra-guide-font-size',(Number(annotations[index]?.font?.size)||12)+'px');group.style.setProperty('--bra-corner-font-size',(Number(annotations[index]?.font?.size)||13)+'px');group.classList.toggle('bra-module-group',name.startsWith('BRA_MODULE_GROUP::'));group.classList.toggle('bra-module-note',name.startsWith('BRA_MODULE_NOTE::'));group.classList.toggle('bra-selection-info-annotation',name.startsWith('BRA_SELECTION_INFO'));group.classList.toggle('bra-single-gene-statistic',name.startsWith('BRA_SELECTION_INFO_SINGLE_STAT_'));group.style.setProperty('--bra-stat-font-size',(Number(annotations[index]?.font?.size)||12)+'px');group.classList.toggle('bra-circos-track-label',name.startsWith('BRA_CIRCOS_TRACK_'));group.classList.toggle('bra-circos-key-label',name.startsWith('BRA_CIRCOS_KEY_'));group.classList.toggle('bra-circos-term-label',name.startsWith('BRA_CIRCOS_TERM_'));group.style.setProperty('--bra-circos-term-font-size',(Number(annotations[index]?.font?.size)||9)+'px');group.classList.toggle('bra-chord-label',name.startsWith('BRA_CHORD_TERM_LABEL::')||name.startsWith('BRA_CHORD_GENE_LABEL::'));});
}
function bindSelectionPanelDrag(g){
  if(!g||g.__braSelectionPanelDragBound)return;g.__braSelectionPanelDragBound=true;
  const mark=()=>{const groups=[...(g.querySelectorAll?.('.infolayer .annotation')||[])],annotations=Array.isArray(g.layout?.annotations)?g.layout.annotations:[];groups.forEach((group,index)=>group.classList.toggle('bra-cell-label-draggable',String(annotations[index]?.name||'')==='BRA_SELECTION_INFO_PANEL'));};
  mark();g.on('plotly_afterplot',mark);
  g.addEventListener('pointerdown',event=>{
    if(event.button!==0||event.target?.closest?.('.modebar'))return;const group=event.target?.closest?.('.infolayer .annotation');if(!group)return;const groups=[...(g.querySelectorAll?.('.infolayer .annotation')||[])],index=groups.indexOf(group),annotation=g.layout?.annotations?.[index];if(index<0||String(annotation?.name||'')!=='BRA_SELECTION_INFO_PANEL')return;
    const start={id:event.pointerId,index,x:event.clientX,y:event.clientY,valueX:Number(annotation.x),valueY:Number(annotation.y)};if(!Number.isFinite(start.valueX)||!Number.isFinite(start.valueY))return;g.__braSelectionPanelDrag=start;event.preventDefault();event.stopPropagation();
    const move=moveEvent=>{const drag=g.__braSelectionPanelDrag;if(!drag||moveEvent.pointerId!==drag.id)return;const size=g?._fullLayout?._size||{},width=Math.max(1,Number(size.w)||g.clientWidth||1),height=Math.max(1,Number(size.h)||g.clientHeight||1),nextX=drag.valueX+(moveEvent.clientX-drag.x)/width,nextY=drag.valueY-(moveEvent.clientY-drag.y)/height,prefix=`annotations[${drag.index}]`,point=pointCoordinates(g,g?.__braPrimarySelection?.match),geometry=point?selectionPanelGeometry(g,point,{x:nextX,y:nextY}):null,safeX=geometry?.panel.x??Math.max(.04,Math.min(.96,nextX)),safeY=geometry?.panel.y??Math.max(.04,Math.min(.96,nextY)),update={[prefix+'.x']:safeX,[prefix+'.y']:safeY};if(geometry){update[prefix+'.xanchor']=geometry.xanchor;update[prefix+'.yanchor']=geometry.yanchor;}g.__braSelectionPanelPosition={x:safeX,y:safeY};try{Plotly.relayout(g,update);}catch(_err){}moveEvent.preventDefault();moveEvent.stopPropagation();};
    const stop=upEvent=>{const drag=g.__braSelectionPanelDrag;if(!drag||upEvent.pointerId!==drag.id)return;window.removeEventListener('pointermove',move,true);window.removeEventListener('pointerup',stop,true);window.removeEventListener('pointercancel',stop,true);g.__braSelectionPanelDrag=null;upEvent.preventDefault();upEvent.stopPropagation();};
    window.addEventListener('pointermove',move,true);window.addEventListener('pointerup',stop,true);window.addEventListener('pointercancel',stop,true);
  },true);
}
async function prepareFunctionalPresentation(g){
  if(g.layout?.meta?.bra_kind!=='module_trait')return;const trace=g.data.find(t=>t.type==='heatmap');if(!trace)return;const full=g._fullData[g.data.indexOf(trace)]||trace,x=Array.from(full.x||[]),z=Array.from(full.z||[]),keep=[],signatures=new Set();
  x.forEach((trait,index)=>{const label=String(trait).replace(/^\.?condition=/,''),signature=JSON.stringify([label,z.map(row=>row[index])]);if(!signatures.has(signature)){signatures.add(signature);keep.push(index);}});if(keep.length===x.length)return;
  const update={x:[keep.map(i=>x[i])],z:[z.map(row=>keep.map(i=>row[i]))]};if(Array.isArray(trace.customdata))update.customdata=[trace.customdata.map(row=>keep.map(i=>row[i]))];await Plotly.restyle(g,update,[g.data.indexOf(trace)]);
}
async function showGseaTerm(g,id){
  const term=(g.layout.meta.bra_enrichment_term_catalog||[]).find(term=>String(term.id)===String(id));if(!term)return false;const revision=g.__braProfileRevision=(g.__braProfileRevision||0)+1,meta=g.layout.meta,figure=await gseaMultiFigure(g,[term],meta);if(revision!==g.__braProfileRevision)return false;
  g.__braGseaProfileHeader=`<b>${safeHtml(term.id)} · ${safeHtml(term.label)}</b><br>ES ${statisticText(term.es)} · NES ${statisticText(term.nes)} · Adjusted p ${statisticText(term.padj)}`;
  figure.layout.updatemenus=[];figure.layout.yaxis2={...figure.layout.yaxis2,showticklabels:false,range:[0,2]};g.__braGseaChanging=true;try{await Plotly.react(g,figure.data,figure.layout,g._context||{});}finally{g.__braGseaChanging=false;}updateGseaHeader(g);if(g.__braLastAppearance)await applyAppearance(g,g.__braLastAppearance);fitEmbedded(g);return true;
}
function multiEnrichmentFigure(g,rows,meta){
  const points=rows.flatMap((term,index)=>(term.points||[]).map(point=>({...point,term,index}))),dataTrace=(g.__braMultiTemplate||(g.__braMultiTemplate=g.data.find(t=>t.meta?.bra_role!=='size_legend'))),keyTraces=g.data.filter(t=>t.meta?.bra_role==='size_legend'),counts=points.map(p=>p.count),max=Math.max(1,...counts),trace={...dataTrace,x:points.map(p=>p.contrast),y:points.map(p=>p.index),customdata:points.map(p=>['BRA_SELECTION',p.term.term_id||p.term.id,p.term.label,p.genes,p.count,p.padj]),marker:{...dataTrace.marker,color:points.map(p=>-Math.log10(Math.max(p.padj,1e-300))),size:counts,sizemode:'area',sizeref:2*max/(26*26)},selectedpoints:null},layout={...g.layout,meta,yaxis:{...g.layout.yaxis,tickmode:'array',tickvals:rows.map((_t,i)=>i),ticktext:rows.map(t=>wrapFullChordLabel(t.label,32)),range:[rows.length-.5,-.5]},annotations:(g.layout.annotations||[]).filter(a=>!String(a.name||'').startsWith('BRA_SELECTION_INFO'))};return {data:[trace,...keyTraces],layout};
}

async function bind(){
  const g=graph();if(!g||typeof g.on!=='function'){setTimeout(bind,50);return;}if(g.__braSpecializedEventsBound)return;
  if(g.layout?.meta?.bra_kind==='enrichment_circos'){const members=new Map((g.data||[]).flatMap(trace=>Array.from(trace.customdata||[])).filter(custom=>Array.isArray(custom)&&custom[0]==='BRA_SELECTION'&&typeof custom[3]==='string'&&custom[3]).map(custom=>[String(custom[1]),custom[3]]));for(const row of g.layout.meta.bra_enrichment_term_catalog||[])if(!row.genes&&members.has(String(row.id)))row.genes=members.get(String(row.id));}
g.__braSpecializedEventsBound=true;await initializeDEPresentation(g);await prepareFunctionalPresentation(g);g.on('plotly_relayout',update=>{if(foldComparisonPlot(g)&&(update['xaxis.autorange']===true||update['yaxis.autorange']===true))g.__braFoldCornerFit=null;if(('legend.x' in update||'legend.y' in update)&&(!foldComparisonPlot(g)||g.__braFoldLegendMoved))send({type:'bra-specialized-legend-position',position:{x:g.layout.legend.x,y:g.layout.legend.y}});});specializedAxisTitleDefaults(g);scheduleNativeAxisTitleCase(g);bindGseaLocator(g);updateGseaHeader(g);formatPopupFieldTemplates(g);rememberTopVariableHeatmap(g);fitEmbedded(g);bindColorbarDrag(g);bindCellLabelDrag(g);bindSelectionPanelDrag(g);bindBlankSelectionRestore(g);bindDERegionClicks(g);markSelectionInfoAnnotations(g);g.on('plotly_afterplot',()=>{scheduleNativeAxisTitleCase(g);scheduleDERegions(g);markSelectionInfoAnnotations(g);updateGseaHeader(g);alignGseaProfileTitles(g);scheduleCircosTermLabels(g);queueFigureSnapshot(g);});alignGseaProfileTitles(g);scheduleCircosTermLabels(g);
  if(g.layout?.meta?.bra_kind==='gsea_nes_significance'){g.__braGseaInitialView=Object.fromEntries(['xaxis','yaxis','yaxis2'].map(axis=>[axis,g._fullLayout?.[axis]?.range||g.layout[axis]?.range]).filter(([,range])=>Array.isArray(range)&&range.length===2&&range.every(Number.isFinite)).map(([axis,range])=>[axis,[...range]]));g.__braLegendDefault={x:g.layout.legend?.x??0,y:g.layout.legend?.y??1.04};g.on('plotly_relayout',update=>{if('legend.x' in update||'legend.y' in update)send({type:'bra-specialized-legend-position',position:{x:g.layout.legend.x,y:g.layout.legend.y}});});}
  if(g.layout?.meta?.bra_kind==='single_gene_expression'){
    g.on('plotly_beforehover',()=>selectionInfoEnabled()?false:true);
    g.on('plotly_hover',()=>{if(selectionInfoEnabled()&&!g.__braStatisticsApplying)scheduleSingleGeneStatistics(g);});
    g.on('plotly_unhover',()=>scheduleSingleGeneStatistics(g));
    g.on('plotly_afterplot',()=>scheduleSingleGeneStatistics(g));
    g.addEventListener('mouseleave',()=>scheduleSingleGeneStatistics(g));
  }
  if(String(g.layout?.meta?.bra_filename||'').replaceAll(' ','_')==='expression_trend_clusters_interactive.html'){
    const selectPattern=label=>{const match=String(label||'').match(/Pattern\s+(\d+)/i);if(match)send({type:'bra-pattern-selection',pattern:match[1]});};
    g.on('plotly_click',event=>{const trace=event.points?.[0]?.data;if(!trace)return;selectPattern(trace.name||(g.data||[]).find(item=>(item.yaxis||'y')===(trace.yaxis||'y')&&/Pattern\s+\d+/i.test(item.name||''))?.name);});
    g.on('plotly_clickannotation',event=>selectPattern(event.annotation?.text));
    const annotations=(g.layout.annotations||[]).map(annotation=>/Pattern\s+\d+/i.test(annotation.text||'')?{...annotation,captureevents:true}:annotation);await Plotly.relayout(g,{annotations});
  }
  g.on('plotly_click',event=>{
    // A pinned box hover leaves _hoverdata set even over empty space. Its
    // synthetic click must not cancel a physical background deselection.
    if(g.layout?.meta?.bra_kind==='single_gene_expression')return;
    if(Date.now()<Number(g.__braRegionClickHandledUntil||0))return;
    const point=event?.points?.[0];if(!point)return;if(['sample_pca_2d','sample_pca_3d'].includes(g.layout?.meta?.bra_kind)){const trace=g.data?.[Number(point.curveNumber)],sample=String(point.text??trace?.text?.[Number(point.pointNumber)]??'').trim();if(sample){g.__braLastDataClickAt=Date.now();send({type:'bra-specialized-samples',samples:[sample]});}return;}if(String(g.layout?.meta?.bra_kind||'').startsWith('gsea_')){g.__braLastDataClickAt=Date.now();gseaClick(g,point);return;}const trace=g.data?.[Number(point.curveNumber)],fallback=trace?.customdata?.[Number(point.pointNumber)];let payload=parseSelection(point.customdata??fallback);
    if(payload){g.__braLastDataClickAt=Date.now();selectPlotPayload(g,payload,point);}
  });
  g.on('plotly_clickannotation',event=>{if(Date.now()<Number(g.__braCellClickHandledUntil||0))return;g.__braLastDataClickAt=Date.now();const index=Number(event?.index),meta=g?.layout?.meta||{},name=String(g.layout?.annotations?.[index]?.name||'');if(foldComparisonPlot(g)&&name.startsWith('BRA_FC_QUADRANT_')){selectFoldQuadrant(g,name.slice('BRA_FC_QUADRANT_'.length));return;}if(meta.bra_kind==='enrichment_circos'&&name.startsWith('BRA_CIRCOS_TERM_')){const row=(meta.bra_enrichment_term_catalog||[]).find(row=>String(row.id)===name.slice('BRA_CIRCOS_TERM_'.length));if(row){const custom=enrichmentSelectionCustom(row);custom[3]=row.genes||'';selectPlotPayload(g,parseSelection(custom));}return;}const selections=meta.bra_annotation_selections;if(Number.isInteger(index)&&Array.isArray(selections)){const payload=parseSelection(selections[index]);if(payload)selectPlotPayload(g,payload);}});
  g.on('plotly_buttonclicked',event=>{if(g.layout?.meta?.bra_kind==='gsea_profile'&&event?.button?.args?.[1]?.title?.text)g.__braGseaNativeTitle=event.button.args[1].title.text;if(g.__braHasSelection){queueSelectionClear(g,{restoreTopVariable:true});send({type:'bra-specialized-clear-selection'});}if(g.layout?.meta?.bra_kind==='gsea_profile'){const visible=event?.button?.args?.[0]?.visible||[],trace=(g.data||[]).find((trace,index)=>visible[index]&&trace.meta?.bra_role==='gsea_es'),payload=parseSelection(trace?.meta?.bra_selection);if(payload)send(payload);}setTimeout(()=>{if(window.__braLastAppearance)applyAppearance(g,window.__braLastAppearance);queueFigureSnapshot(g);},60);});
  if(g?.layout?.meta?.bra_kind==='enrichment_circos'){g.addEventListener('wheel',event=>{event.preventDefault();polarZoom(g,event.deltaY<0?.72:1.38);},{passive:false});g.style.cursor='';}
  window.addEventListener('message',event=>{const p=event?.data;if(!p)return;if(p.type==='bra-de-contrast'){if(event.source===window.parent)applyDEContrast(g,p);return;}if(p.type==='bra-single-gene-comparison'){if(event.source!==window.parent)return;g.__braExpressionConditions=Array.isArray(p.conditions)?p.conditions.map(String):null;if(g.__braHasSelection&&g.__braSelectedGenes?.length)singleGeneExpression(g,g.__braSelectedGenes[0]);return;}if(p.type==='bra-specialized-code-request'){sendFigureSnapshot(g,p.requestId);return;}if(p.type==='bra-enrichment-term-selection'){applyEnrichmentTermSelection(g,p);return;}if(p.type==='bra-highlight-gene')highlightGene(g,p.gene,p.annotations);else if(p.type==='bra-highlight-genes')highlightGenes(g,p.genes,p.annotations);else if(p.type==='bra-highlight-term')highlightTerms(g,p.terms?.length?p.terms:[p.term]);else if(p.type==='bra-highlight-category')highlightTerms(g,p.categories?.length?p.categories:[p.category]);else if(p.type==='bra-gene-annotations'){mergeGeneAnnotations(g,p.annotations,{replace:p.replace===true});Promise.all([refreshRankedGeneProducts(g),refreshNetworkNodeDetails(g)]).then(()=>{if(g.__braPrimarySelection)refreshPersistentSelection(g);queueFigureSnapshot(g);});}else if(p.type==='bra-specialized-appearance'){
    if(g.layout?.meta?.bra_kind==='de_ma'){
      Promise.resolve().then(()=>applyAppearance(g,p)).then(()=>{
        send({type:'bra-ma-appearance-applied'});queueFigureSnapshot(g);
      }).catch(()=>send({type:'bra-ma-appearance-applied'}));
    }else{Promise.resolve(applyAppearance(g,p)).then(()=>{send({type:'bra-specialized-appearance-applied'});queueFigureSnapshot(g);}).catch(error=>{console.warn('Plot appearance failed',error);send({type:'bra-specialized-appearance-applied',error:String(error)});});}
  }else if(p.type==='bra-specialized-command'){command(g,p);queueFigureSnapshot(g);}else if(p.type==='bra-specialized-view'){applyView(g,p.view);queueFigureSnapshot(g);}});
  window.addEventListener('resize',()=>fitEmbedded(g));send({type:'bra-specialized-ready',...sampleGroupAppearance(g),...networkAppearance(g),capabilities:{...plotCapabilities(g),maAppearanceCommit:true}});sendEnrichmentTermState(g);
}
if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',bind);else bind();
})();
</script>"""
        text = text.replace('</head>', css + '</head>', 1)
        text = text.replace('<body>', '<body>' + toolbar, 1)
        text = text.replace('</body>', export_script + selection_script + '</body>', 1)
        output_path.write_text(text, encoding="utf-8")
    except OSError:
        raise


def safe_neg_log10(values: pd.Series) -> pd.Series:
    numeric = pd.to_numeric(values, errors="coerce").fillna(1.0)
    numeric = numeric.clip(lower=np.finfo(float).tiny, upper=1.0)
    return -np.log10(numeric)


DOT_PLOT_DOMAIN_RIGHT = .72
DOT_SIZE_LEGEND_X = .9490
# Plotly anchors the complete colorbar box (strip, ticks, and title), not just
# the colored strip.  A small independent right shift aligns the strip itself
# with the size-key marker centres above it.
DOT_COLORBAR_X = 1.0125
DOT_LEGEND_DOMAIN = [.9315, .9665]


def _bubble_pixel_diameters(
    values: pd.Series | list[float], minimum: float = 7.0, maximum: float = 30.0,
    reference_max: float | None = None,
) -> list[float]:
    """Map gene counts to explicit marker diameters shared by data and size key."""
    numeric = pd.to_numeric(pd.Series(values), errors="coerce")
    positive = numeric.loc[numeric.gt(0)]
    scale_max = float(reference_max) if reference_max and reference_max > 0 else (
        float(positive.max()) if not positive.empty else 1.0
    )
    return [
        float(minimum) if pd.isna(value) or float(value) <= 0 else
        max(float(minimum), float(maximum) * math.sqrt(min(1.0, float(value) / scale_max)))
        for value in numeric
    ]


def _bubble_maximum_diameter(point_count: int) -> float:
    """Keep dense enrichment rows separate without changing count-to-area scaling."""
    return float(max(18, 30 - 2 * max(0, int(point_count) - 8)))


def _add_dot_size_legend(
    fig: go.Figure,
    values: pd.Series,
    title: str = "Number of genes",
    *,
    legend_x: float = DOT_SIZE_LEGEND_X,
    legend_domain: list[float] | None = None,
) -> None:
    """Add a pixel-faithful Plotly size key without browser legend rescaling."""
    raw = pd.to_numeric(pd.Series(values), errors="coerce")
    numeric = sorted({float(value) for value in raw.dropna() if float(value) > 0})
    if not numeric:
        return
    reference_max = numeric[-1]
    maximum_diameter = _bubble_maximum_diameter(len(raw))
    plotted_diameters = _bubble_pixel_diameters(
        raw, maximum=maximum_diameter, reference_max=reference_max,
    )
    offset = 0
    for trace in fig.data:
        marker = getattr(trace, "marker", None)
        marker_size = getattr(marker, "size", None)
        if marker_size is None:
            continue
        point_count = len(trace.x) if getattr(trace, "x", None) is not None else len(marker_size)
        diameters = plotted_diameters[offset:offset + point_count]
        if len(diameters) != point_count:
            continue
        trace.update(marker={"size": diameters, "sizemode": "diameter", "sizeref": 1})
        offset += point_count
    representative = list(dict.fromkeys((numeric[0], numeric[len(numeric) // 2], numeric[-1])))
    key_diameters = _bubble_pixel_diameters(
        representative, maximum=maximum_diameter, reference_max=reference_max,
    )
    labels = [str(int(value)) if value.is_integer() else f"{value:g}" for value in representative]
    # Keep each circle and its numeric label on the same vertical centreline as
    # the p-value colour bar.  Side-positioned text made the size key read as a
    # second, slightly right-shifted column even when the marker centres agreed.
    positions = [2 * index for index in reversed(range(len(representative)))]
    fig.add_trace(go.Scatter(
        x=[0.0] * len(representative), y=positions, mode="markers+text",
        marker={
            "size": key_diameters, "sizemode": "diameter", "sizeref": 1,
            "color": "#9aa9a0", "line": {"width": 0},
        },
        text=labels, textposition="bottom center", cliponaxis=False,
        xaxis="x2", yaxis="y2", showlegend=False, hoverinfo="skip",
        meta={"bra_role": "size_legend", "bra_size_values": representative,
              "bra_pixel_diameters": key_diameters},
    ))
    legend_domain = list(legend_domain or DOT_LEGEND_DOMAIN)
    fig.add_annotation(
        name="BRA_SIZE_KEY_TITLE", text=title, xref="paper", yref="paper",
        x=legend_x, y=.955, xanchor="center", yanchor="bottom", showarrow=False,
        font={"size": 12, "color": "#233329"},
    )
    meta = dict(fig.layout.meta) if isinstance(fig.layout.meta, dict) else {}
    meta["bra_size_key"] = {
        "title": title, "counts": representative, "pixel_diameters": key_diameters,
        "reference_max": reference_max, "renderer": "plotly_size_key",
        "center_x": legend_x, "maximum_diameter": maximum_diameter,
    }
    fig.update_layout(
        meta=meta,
        xaxis2={"domain": legend_domain, "range": [-.5, .5], "visible": False,
                "fixedrange": True, "anchor": "y2"},
        yaxis2={"domain": [.73, .94], "range": [-.85, max(.75, 2 * (len(positions) - 1) + .75)],
                "visible": False, "fixedrange": True, "anchor": "x2"},
    )


def _wrap_plot_label(value: object, width: int = 32, max_lines: int = 3) -> str:
    """Wrap a long biological category into a small number of Plotly lines."""
    words = str(value or "").split()
    if not words:
        return ""
    lines: list[str] = []
    current = ""
    for word in words:
        proposed = word if not current else current + " " + word
        if len(proposed) <= width or not current:
            current = proposed
        else:
            lines.append(current)
            current = word
            if len(lines) >= max_lines - 1:
                break
    if current and len(lines) < max_lines:
        lines.append(current)
    consumed = " ".join(lines)
    original = " ".join(words)
    if len(consumed) < len(original) and lines:
        lines[-1] = (lines[-1][: max(1, width - 1)].rstrip() + "…")
    return "<br>".join(lines)


def _adaptive_dag_labels(
    nodes: Iterable[str],
    positions: dict[str, tuple[float, float]],
    names: dict[str, str],
    priorities: dict[str, float],
    *,
    maximum: int = 12,
) -> dict[str, tuple[str, str]]:
    """Choose a small collision-aware set of visible GO DAG labels.

    Every node keeps its complete hover text.  This helper only decides which
    enriched nodes receive always-visible text and on which side of the marker.
    """
    priority = lambda node: priorities.get(node, math.inf) if math.isfinite(priorities.get(node, math.inf)) else math.inf
    candidates = sorted(
        (node for node in nodes if node in positions),
        key=lambda node: (priority(node), str(names.get(node, node)).casefold(), node),
    )
    if not candidates:
        return {}
    xs = [positions[node][0] for node in candidates]
    ys = [positions[node][1] for node in candidates]
    x_span = max(max(xs) - min(xs), 1.0)
    y_span = max(max(ys) - min(ys), 1.0)
    placed: list[tuple[float, float, float, float]] = []
    selected: dict[str, tuple[str, str]] = {}
    centre_x = (min(xs) + max(xs)) / 2
    for node in candidates:
        if len(selected) >= maximum:
            break
        label = _wrap_plot_label(names.get(node, node), 24, 3)
        lines = label.split("<br>")
        half_width = x_span * min(0.20, max(0.065, max(map(len, lines), default=8) * 0.0065))
        half_height = y_span * min(0.13, max(0.045, len(lines) * 0.038))
        x, y = positions[node]
        normalized_x = (x - centre_x) / x_span
        if normalized_x >= .22:
            placements = (("top left", -.08, .10), ("bottom left", -.08, -.10),
                          ("top right", .08, .10), ("bottom right", .08, -.10))
        elif normalized_x <= -.22:
            placements = (("top right", .08, .10), ("bottom right", .08, -.10),
                          ("top left", -.08, .10), ("bottom left", -.08, -.10))
        else:
            placements = (("top right", .08, .10), ("top left", -.08, .10),
                          ("bottom right", .08, -.10), ("bottom left", -.08, -.10))
        for text_position, x_fraction, y_fraction in placements:
            centre_x = x + x_fraction * x_span
            centre_y = y + y_fraction * y_span
            box = (centre_x - half_width, centre_x + half_width, centre_y - half_height, centre_y + half_height)
            if any(not (box[1] < old[0] or box[0] > old[1] or box[3] < old[2] or box[2] > old[3]) for old in placed):
                continue
            placed.append(box)
            selected[node] = (label, text_position)
            break
    return selected


def _wrap_full_plot_label(value: object, width: int = 32) -> str:
    """Wrap a biological label without replacing any of it with an ellipsis."""
    words = str(value or "").split()
    if not words:
        return ""
    lines: list[str] = []
    current = ""
    for word in words:
        proposed = word if not current else current + " " + word
        if len(proposed) <= width or not current:
            current = proposed
        else:
            lines.append(current)
            current = word
    if current:
        lines.append(current)
    return "<br>".join(lines)


VOLCANO_COLORSCALE = [
    [0.0, "#2c7bb6"],
    [0.25, "#75c8a5"],
    [0.5, "#ffffbf"],
    [0.75, "#fdae61"],
    [1.0, "#d7191c"],
]


def build_volcano_figure(
    result: pd.DataFrame,
    lfc_col: str,
    p_col: str,
    *,
    lfc_cutoff: float = 1.0,
    p_cutoff: float = 0.05,
    label_count: int = 5,
    minimum_point_size: float = 5.0,
    maximum_point_size: float = 18.0,
    display_lfc_column: str | None = None,
) -> go.Figure:
    """Build the suite's publication-style interactive volcano plot."""
    frame = result.copy()
    frame[lfc_col] = pd.to_numeric(frame[lfc_col], errors="coerce")
    display_col = display_lfc_column or lfc_col
    if display_col not in frame:
        raise ValueError(f"Requested LFC display column is unavailable: {display_col}")
    frame[display_col] = pd.to_numeric(frame[display_col], errors="coerce")
    frame[p_col] = pd.to_numeric(frame[p_col], errors="coerce")
    frame = frame.dropna(subset=[lfc_col, p_col]).copy()
    frame[p_col] = frame[p_col].clip(lower=np.finfo(float).tiny, upper=1.0)
    frame["minus_log10_p"] = -np.log10(frame[p_col])
    frame["direction"] = "Not significant"
    significant = frame[p_col].le(p_cutoff) & frame[lfc_col].abs().ge(lfc_cutoff)
    frame.loc[significant & frame[lfc_col].gt(0), "direction"] = "Upregulated"
    frame.loc[significant & frame[lfc_col].lt(0), "direction"] = "Downregulated"

    score = frame["minus_log10_p"].clip(upper=frame["minus_log10_p"].quantile(0.99))
    if score.max() > score.min():
        marker_size = minimum_point_size + (maximum_point_size - minimum_point_size) * (
            (score - score.min()) / (score.max() - score.min())
        )
    else:
        marker_size = pd.Series((minimum_point_size + maximum_point_size) / 2, index=frame.index)

    gene = frame["gene_id"].astype(str) if "gene_id" in frame else frame.index.astype(str)
    raw_p_col = first_existing(frame, ["pvalue", "PValue", "P.Value"])
    adjusted_col = first_existing(frame, ["padj", "FDR", "adj.P.Val"])
    raw_values = pd.to_numeric(frame[raw_p_col], errors="coerce") if raw_p_col else frame[p_col]
    adjusted_values = pd.to_numeric(frame[adjusted_col], errors="coerce") if adjusted_col else frame[p_col]
    customdata = np.column_stack([
        np.full(len(frame), "BRA_SELECTION", dtype=object),
        gene,
        gene,
        gene,
        raw_values,
        adjusted_values,
        frame["direction"],
        frame[lfc_col],
    ])

    fig = go.Figure()
    fig.add_trace(
        go.Scatter(
            x=frame[display_col],
            y=frame["minus_log10_p"],
            mode="markers",
            name="Genes",
            customdata=customdata,
            meta=lfc_display_metadata(frame, lfc_col),
            marker={
                "size": marker_size,
                "color": frame[lfc_col],
                "colorscale": VOLCANO_COLORSCALE,
                "cmid": 0,
                "showscale": True,
                "colorbar": {"title": "log₂ fold change"},
                "opacity": 0.76,
                "line": {"width": 0.35, "color": "rgba(45,55,48,0.45)"},
            },
            hovertemplate=(
                "<b>%{customdata[1]}</b><br>"
                "log₂ fold change: %{x:.4g}<br>"
                "original log₂ fold change: %{customdata[7]:.4g}<br>"
                "−log₁₀(selected p): %{y:.4g}<br>"
                "raw p-value: %{customdata[4]:.4g}<br>"
                "adjusted p-value: %{customdata[5]:.4g}<br>"
                "status: %{customdata[6]}<br>"
                "<extra></extra>"
            ),
        )
    )

    threshold_y = -math.log10(max(p_cutoff, np.finfo(float).tiny))
    fig.add_vline(x=-lfc_cutoff, line_dash="dash", line_color="#3f4942", line_width=1)
    fig.add_vline(x=lfc_cutoff, line_dash="dash", line_color="#3f4942", line_width=1)
    fig.add_hline(y=threshold_y, line_dash="dashdot", line_color="#3f4942", line_width=1)

    labelled_parts = []
    for direction, ascending in (("Downregulated", True), ("Upregulated", False)):
        candidates = frame.loc[frame["direction"].eq(direction)].sort_values(
            ["minus_log10_p", lfc_col], ascending=[False, ascending]
        )
        labelled_parts.append(candidates.head(max(0, int(label_count))))
    labelled = pd.concat(labelled_parts) if labelled_parts else frame.iloc[0:0]
    for index, (_, row) in enumerate(labelled.iterrows()):
        is_up = row[lfc_col] > 0
        fig.add_annotation(
            x=row[display_col],
            y=row["minus_log10_p"],
            text=str(row.get("gene_id", row.name)),
            showarrow=True,
            arrowhead=0,
            arrowwidth=1,
            arrowcolor="#465149",
            ax=(18 if is_up else -18) + (index % 2) * (5 if is_up else -5),
            ay=-12 - (index % 3) * 5,
            bgcolor="rgba(255,255,255,0.72)",
            borderpad=1,
        )

    up_count = int(frame["direction"].eq("Upregulated").sum())
    down_count = int(frame["direction"].eq("Downregulated").sum())
    fig.add_annotation(x=0.18, y=0.96, xref="paper", yref="paper", text=f"Down {down_count}", showarrow=True, ax=55, ay=0, arrowhead=2, arrowcolor="#4b9bc2", font={"color": "#4b9bc2", "size": 14})
    fig.add_annotation(x=0.82, y=0.96, xref="paper", yref="paper", text=f"Up {up_count}", showarrow=True, ax=-55, ay=0, arrowhead=2, arrowcolor="#d94b42", font={"color": "#d94b42", "size": 14})
    fig.update_layout(
        title="Interactive volcano plot",
        plot_bgcolor="#ffffff",
        paper_bgcolor="#ffffff",
        xaxis_title="log₂ fold change (shrunken)" if display_col != lfc_col else "log₂ fold change (original)",
        yaxis_title=f"−log₁₀({p_col})",
        hovermode="closest",
        legend={"orientation": "h", "y": -0.18},
    )
    return fig


def first_existing(df: pd.DataFrame, names: Iterable[str]) -> str | None:
    for name in names:
        if name in df.columns:
            return name
    return None


def lfc_display_metadata(frame: pd.DataFrame, lfc_col: str) -> dict:
    """Attach diagnostic display values; never replace native inferential columns."""
    values = lambda column: [float(value) if pd.notna(value) and np.isfinite(value) else None for value in pd.to_numeric(frame[column], errors="coerce")]
    metadata = {"bra_lfc_original": values(lfc_col)}
    shrunken = first_existing(frame, ["log2FoldChange_shrunken", "shrunkenLog2FoldChange"])
    if shrunken and pd.to_numeric(frame[shrunken], errors="coerce").notna().any():
        metadata["bra_lfc_shrunken"] = values(shrunken)
    return metadata


def plot_selection(config: dict, defaults: set[str]) -> set[str]:
    """Return selected plot identifiers, preserving legacy all-plot behaviour."""
    raw = config.get("plots")
    if raw is None or raw == "" or (isinstance(raw, (list, tuple, set)) and len(raw) == 0):
        return set(defaults)
    if isinstance(raw, str):
        return {raw}
    return {str(item) for item in raw}


def _track_text(value: object) -> str:
    """Return a single-line value that is safe inside a quoted track attribute."""
    return " ".join(str(value).replace('"', "'").split())


def write_de_bedgraph(config: dict, result: pd.DataFrame | None = None) -> str | None:
    """Write an IGV-ready, signed gene-level log2-fold-change bedGraph track.

    The coordinate table follows the suite's documented convention: ``start``
    and ``end`` are 1-based inclusive gene coordinates. bedGraph is 0-based and
    half-open, so a gene at 1..900 is written as 0..900. Every tested gene with
    a finite fold change is retained; statistical significance remains available
    in the DE table and in the companion audit table.
    """
    annotation_value = str(config.get("annotation_file") or "").strip()
    if not annotation_value:
        print(
            "BEDGRAPH\tSKIPPED\tSupply the optional gene-coordinate table "
            "(gene_id, seqid, start, end) to create the IGV differential-expression track."
        )
        return None

    annotation_path = Path(annotation_value)
    if not annotation_path.is_file():
        raise ValueError(f"The gene-coordinate table was not found: {annotation_path}")

    output_dir = Path(config["output_dir"])
    output_dir.mkdir(parents=True, exist_ok=True)
    if result is None:
        result_path = Path(config.get("result_file") or (output_dir / "differential_expression.tsv"))
        result = normalize_id_column(read_table(str(result_path), dtype={"gene_id": "string"}))
    else:
        result = normalize_id_column(result.copy())

    lfc_col = first_existing(result, ["log2FoldChange", "logFC", "log2fc"])
    if not lfc_col:
        raise ValueError("The DE result does not contain a log2-fold-change column for bedGraph export.")
    padj_col = first_existing(result, ["padj", "FDR", "adj.P.Val"])

    annotation = normalize_id_column(read_table(str(annotation_path), dtype={"gene_id": "string"}))
    seq_col = first_existing(annotation, ["seqid", "contig", "chromosome", "sequence", "Chr", "chr"])
    start_col = first_existing(annotation, ["start", "Start", "gene_start"])
    end_col = first_existing(annotation, ["end", "End", "gene_end"])

    # RNA Processing historically exported descriptive gene_metadata.tsv without
    # coordinates, while the adjacent featureCounts SAF file retained the exact
    # normalized intervals.  Reuse that SAF automatically so old projects can
    # still obtain the IGV track without asking the user for another file.
    if not (seq_col and start_col and end_col):
        saf_path = annotation_path.parent / "features.saf"
        if saf_path.is_file():
            saf = read_table(str(saf_path), dtype={"gene_id": "string", "GeneID": "string"})
            saf_id = first_existing(saf, ["GeneID", "gene_id", "gene", "ID"])
            saf_seq = first_existing(saf, ["Chr", "seqid", "contig", "chromosome", "sequence"])
            saf_start = first_existing(saf, ["Start", "start", "gene_start"])
            saf_end = first_existing(saf, ["End", "end", "gene_end"])
            if saf_id and saf_seq and saf_start and saf_end:
                annotation = saf[[saf_id, saf_seq, saf_start, saf_end]].copy()
                annotation.columns = ["gene_id", "seqid", "start", "end"]
                seq_col, start_col, end_col = "seqid", "start", "end"
                print(f"BEDGRAPH_COORDINATES\tUsing RNA Processing SAF coordinates: {saf_path}")

    missing = [
        label
        for label, column in (("seqid", seq_col), ("start", start_col), ("end", end_col))
        if not column
    ]
    if missing:
        raise ValueError(
            "The gene-coordinate table cannot create a bedGraph because it lacks: "
            + ", ".join(missing)
            + ". Required columns are gene_id, seqid, start, and end."
        )

    coordinates = annotation[["gene_id", seq_col, start_col, end_col]].copy()
    coordinates.columns = ["gene_id", "seqid", "start", "end"]
    coordinates["gene_id"] = coordinates["gene_id"].astype(str).str.strip()
    coordinates["seqid"] = coordinates["seqid"].astype(str).str.strip()
    coordinates["start"] = pd.to_numeric(coordinates["start"], errors="coerce")
    coordinates["end"] = pd.to_numeric(coordinates["end"], errors="coerce")
    coordinates["start_1based"] = coordinates[["start", "end"]].min(axis=1)
    coordinates["end_1based"] = coordinates[["start", "end"]].max(axis=1)
    valid_coordinates = (
        coordinates["gene_id"].ne("")
        & coordinates["seqid"].ne("")
        & coordinates["start_1based"].notna()
        & coordinates["end_1based"].notna()
        & (coordinates["start_1based"] >= 1)
        & (coordinates["end_1based"] >= coordinates["start_1based"])
        & coordinates["start_1based"].eq(np.floor(coordinates["start_1based"]))
        & coordinates["end_1based"].eq(np.floor(coordinates["end_1based"]))
    )
    invalid_coordinate_rows = int((~valid_coordinates).sum())
    coordinates = coordinates.loc[valid_coordinates, ["gene_id", "seqid", "start_1based", "end_1based"]]
    if coordinates.empty:
        raise ValueError("The gene-coordinate table contains no valid 1-based inclusive intervals.")

    # Multiple CDS/exon rows for one gene are collapsed to the full gene span.
    coordinate_rows_before_collapse = len(coordinates)
    coordinates = (
        coordinates.groupby(["gene_id", "seqid"], as_index=False, sort=False)
        .agg(start_1based=("start_1based", "min"), end_1based=("end_1based", "max"))
    )
    collapsed_coordinate_rows = coordinate_rows_before_collapse - len(coordinates)

    result["gene_id"] = result["gene_id"].astype(str).str.strip()
    result[lfc_col] = pd.to_numeric(result[lfc_col], errors="coerce")
    result_columns = ["gene_id", lfc_col]
    if padj_col:
        result[padj_col] = pd.to_numeric(result[padj_col], errors="coerce")
        result_columns.append(padj_col)
        result = result.sort_values(padj_col, na_position="last", kind="stable")
    duplicate_result_ids = int(result["gene_id"].duplicated(keep="first").sum())
    result = result[result_columns].drop_duplicates("gene_id", keep="first")

    coordinate_matches = coordinates.merge(result, on="gene_id", how="inner", validate="many_to_one")
    coordinate_matched_gene_ids = set(coordinate_matches["gene_id"])
    nonfinite_lfc_gene_count = int(
        coordinate_matches.loc[~np.isfinite(coordinate_matches[lfc_col]), "gene_id"].nunique()
    )
    mapped = coordinate_matches[np.isfinite(coordinate_matches[lfc_col])].copy()
    if mapped.empty:
        raise ValueError(
            "No DE-result gene IDs matched valid gene-coordinate IDs. "
            "Use the same gene identifiers in the count matrix and coordinate table."
        )

    mapped["chromStart"] = mapped["start_1based"].astype(np.int64) - 1
    mapped["chromEnd"] = mapped["end_1based"].astype(np.int64)
    mapped = mapped[mapped["chromEnd"] > mapped["chromStart"]].copy()
    mapped = mapped.sort_values(["seqid", "chromStart", "chromEnd", "gene_id"], kind="stable")

    overlap_count = 0
    for _, group in mapped.groupby("seqid", sort=False):
        previous_end = -1
        for start, end in zip(group["chromStart"], group["chromEnd"]):
            if int(start) < previous_end:
                overlap_count += 1
            previous_end = max(previous_end, int(end))

    test_level = _track_text(config.get("test_level") or "test")
    reference_level = _track_text(config.get("reference_level") or "reference")
    track_name = _track_text(f"{test_level} vs {reference_level} log2FC")
    description = _track_text(
        f"Signed gene-level log₂ fold change ({test_level} versus {reference_level}); "
        "positive is upregulated and negative is downregulated"
    )
    output_path = output_dir / "differential_expression_log2fc.bedGraph"
    with output_path.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(
            f'track type=bedGraph name="{track_name}" description="{description}" '
            "visibility=full color=34,139,34 altColor=220,20,60 "
            "alwaysZero=on graphType=bar\n"
        )
        for row in mapped.itertuples(index=False):
            handle.write(f"{row.seqid}\t{row.chromStart}\t{row.chromEnd}\t{getattr(row, lfc_col):.8g}\n")

    audit = mapped.rename(columns={lfc_col: "log2FoldChange"}).copy()
    if padj_col:
        audit = audit.rename(columns={padj_col: "adjusted_p_value"})
        alpha = float(config.get("padj_cutoff", 0.05))
        lfc_cutoff = float(config.get("lfc_cutoff", 0.0))
        significant = (
            audit["adjusted_p_value"].notna()
            & (audit["adjusted_p_value"] <= alpha)
            & (audit["log2FoldChange"].abs() >= lfc_cutoff)
        )
        audit["de_status"] = "Not significant"
        audit.loc[significant & (audit["log2FoldChange"] > 0), "de_status"] = "Upregulated"
        audit.loc[significant & (audit["log2FoldChange"] < 0), "de_status"] = "Downregulated"
    audit_columns = [
        "gene_id",
        "seqid",
        "start_1based",
        "end_1based",
        "chromStart",
        "chromEnd",
        "log2FoldChange",
    ]
    for optional_column in ("adjusted_p_value", "de_status"):
        if optional_column in audit.columns:
            audit_columns.append(optional_column)
    audit_path = output_dir / "differential_expression_igv_track_data.tsv"
    audit[audit_columns].to_csv(audit_path, sep="\t", index=False, lineterminator="\n")

    tested_gene_ids = {gene_id for gene_id in result["gene_id"] if gene_id}
    mapped_gene_count = len(coordinate_matched_gene_ids)
    exported_gene_count = int(mapped["gene_id"].nunique())
    unmapped_tested_gene_count = len(tested_gene_ids - coordinate_matched_gene_ids)
    summary_path = output_dir / "analysis_summary.json"
    try:
        summary = {}
        if summary_path.is_file():
            with summary_path.open("r", encoding="utf-8-sig") as handle:
                summary = json.load(handle)
        summary["igv_bedgraph"] = {
            "file": output_path.name,
            "audit_file": audit_path.name,
            "value": "signed gene-level log2FoldChange",
            "coordinate_system": "0-based half-open (converted from 1-based inclusive input)",
            "mapped_genes": mapped_gene_count,
            "exported_genes": exported_gene_count,
            "unmapped_tested_genes": unmapped_tested_gene_count,
            "nonfinite_log2fc_genes": nonfinite_lfc_gene_count,
            "overlapping_intervals": overlap_count,
        }
        with summary_path.open("w", encoding="utf-8", newline="\n") as handle:
            json.dump(summary, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
    except (OSError, ValueError, TypeError) as exc:
        print(f"BEDGRAPH\tWARNING\tCould not update analysis_summary.json: {exc}")

    print(f"BEDGRAPH\t{output_path}")
    print(f"BEDGRAPH_AUDIT\t{audit_path}")
    print(
        "BEDGRAPH_MAPPING\t"
        f"mapped_genes={mapped_gene_count}\t"
        f"exported_genes={exported_gene_count}\t"
        f"unmapped_tested_genes={unmapped_tested_gene_count}\t"
        f"nonfinite_log2fc_genes={nonfinite_lfc_gene_count}\t"
        f"invalid_coordinate_rows={invalid_coordinate_rows}\t"
        f"collapsed_coordinate_rows={collapsed_coordinate_rows}\t"
        f"duplicate_result_ids={duplicate_result_ids}\t"
        f"overlapping_intervals={overlap_count}"
    )
    if overlap_count:
        print(
            "BEDGRAPH\tWARNING\tOverlapping gene coordinates were preserved as separate gene-level bars; "
            "inspect overlapping loci together with the genome annotation in IGV."
        )
    return str(output_path)


def de_plots(config: dict) -> list[str]:
    output_dir = Path(config["output_dir"])
    result_path = config.get("result_file") or str(output_dir / "differential_expression.tsv")
    normalized_path = config.get("normalized_file") or str(output_dir / "normalized_counts.tsv")
    result = normalize_id_column(read_table(result_path, dtype={"gene_id": "string"}))
    normalized = normalize_id_column(read_table(normalized_path, dtype={"gene_id": "string"})).set_index("gene_id")
    # The report already provides the suite's richer configurable Volcano and
    # Circos views. Keep one canonical MA implementation here and do not create
    # duplicate Volcano/circular-genome companion plots.
    selected = plot_selection(config, {"ma", "pca"})
    selected.discard("volcano")
    selected.discard("circular")
    created: list[str] = []

    # The IGV log2FC bedGraph is useful only when a valid gene-coordinate table
    # is available.  Differential-expression statistics and the other plots do
    # not depend on genomic coordinates, so coordinate problems must never turn
    # an otherwise successful DE run into a failed job.
    try:
        bedgraph_path = write_de_bedgraph(config, result)
        if bedgraph_path:
            created.append(bedgraph_path)
    except (ValueError, OSError, KeyError) as exc:
        print(
            "BEDGRAPH\tSKIPPED\t"
            "The optional IGV differential-expression track was not created: "
            f"{exc}"
        )

    lfc_col = first_existing(result, ["log2FoldChange", "logFC", "log2fc"])
    padj_col = first_existing(result, ["padj", "FDR", "adj.P.Val"])
    p_col = first_existing(result, ["pvalue", "PValue", "P.Value"])
    mean_col = first_existing(result, ["baseMean", "logCPM", "AveExpr", "mean_expression"])
    if not lfc_col:
        raise ValueError("The DE result does not contain a log2-fold-change column.")
    if not padj_col:
        padj_col = p_col
    if not padj_col:
        raise ValueError("The DE result does not contain an adjusted or raw p-value column.")

    lfc_cutoff = float(config.get("lfc_cutoff", 1.0))
    padj_cutoff = float(config.get("padj_cutoff", 0.05))
    point_size = float(config.get("plot_point_size", 6))
    result[lfc_col] = pd.to_numeric(result[lfc_col], errors="coerce")
    result[padj_col] = pd.to_numeric(result[padj_col], errors="coerce")
    result["minus_log10_adjusted_p"] = safe_neg_log10(result[padj_col])
    result["status"] = "Not significant"
    result.loc[(result[padj_col] <= padj_cutoff) & (result[lfc_col] >= lfc_cutoff), "status"] = "Upregulated"
    result.loc[(result[padj_col] <= padj_cutoff) & (result[lfc_col] <= -lfc_cutoff), "status"] = "Downregulated"

    hover_cols = ["gene_id"]
    for name in [mean_col, lfc_col, padj_col]:
        if name and name not in hover_cols:
            hover_cols.append(name)

    if "ma" in selected and mean_col:
        result[mean_col] = pd.to_numeric(result[mean_col], errors="coerce")
        plot_frame = result.dropna(subset=["gene_id", mean_col, lfc_col]).copy()
        plot_frame = plot_frame.loc[plot_frame[mean_col].gt(0)]
        status_colours = {
            "Downregulated": "#43a047",
            "Not significant": "#c9d0cc",
            "Upregulated": "#ef5350",
        }
        fig = go.Figure()
        for status_name in ("Downregulated", "Not significant", "Upregulated"):
            frame = plot_frame.loc[plot_frame["status"].eq(status_name)]
            if frame.empty:
                continue
            custom = [
                ["BRA_SELECTION", str(gene), str(gene), str(gene), status_name, mean_value, fold_change, adjusted_p]
                for gene, mean_value, fold_change, adjusted_p in zip(
                    frame["gene_id"], frame[mean_col], frame[lfc_col], frame[padj_col]
                )
            ]
            fig.add_trace(go.Scatter(
                x=frame[mean_col], y=frame[lfc_col], mode="markers", name=status_name,
                customdata=custom,
                meta=lfc_display_metadata(frame, lfc_col),
                marker={"size": point_size, "color": status_colours[status_name], "opacity": 0.78},
                selected={"marker": {"size": max(point_size + 5, 11), "opacity": 1, "color": "#7b2cbf"}},
                unselected={"marker": {"opacity": 0.22}},
                hovertemplate=(
                    "<b>%{customdata[1]}</b><br>Mean expression: %{x:.4g}"
                    "<br>Displayed log₂ fold change: %{y:.4g}<br>Original log₂ FC: %{customdata[6]:.4g}<br>Adjusted p: %{customdata[7]:.3g}"
                    "<br>Status: %{customdata[4]}<extra></extra>"
                ),
            ))
        fig.add_hline(y=0, line_width=1.2, line_color="#6f7d74")
        fig.update_layout(
            title="Interactive MA plot",
            xaxis={"title": "Mean expression", "type": "log", "automargin": True},
            yaxis={"title": "log₂ fold change", "automargin": True},
            legend={"orientation": "h", "y": 1.08},
            meta={"bra_kind": "de_ma"},
            margin={"l": 82, "r": 45, "t": 82, "b": 70},
        )
        write_plot(fig, output_dir / "ma_interactive.html")
        created.append("ma_interactive.html")

    matrix = normalized.apply(pd.to_numeric, errors="coerce").fillna(0.0)
    matrix = np.log2(matrix + 1.0)

    if "pca" in selected:
        variances = matrix.var(axis=1)
        pca_gene_limit = max(50, int(config.get("pca_top_genes", 1000)))
        keep = variances.nlargest(min(pca_gene_limit, len(variances))).index
        sample_matrix = matrix.loc[keep].T
        if sample_matrix.shape[0] < 2 or sample_matrix.shape[1] < 1:
            raise ValueError("PCA requires at least two samples and one variable gene.")
        centered = sample_matrix - sample_matrix.mean(axis=0)
        u, singular_values, _ = np.linalg.svd(centered.to_numpy(), full_matrices=False)
        component_count = min(2, len(singular_values))
        scores = u[:, :component_count] * singular_values[:component_count]
        if component_count == 1:
            scores = np.column_stack([scores[:, 0], np.zeros(scores.shape[0])])
        explained = (singular_values**2) / max(np.sum(singular_values**2), np.finfo(float).tiny)
        if len(explained) == 1:
            explained = np.array([explained[0], 0.0])
        pca = pd.DataFrame({"sample_id": sample_matrix.index.astype(str), "PC1": scores[:, 0], "PC2": scores[:, 1]})
        metadata_path = config.get("metadata_file")
        color_col = None
        if metadata_path and os.path.exists(metadata_path):
            metadata = read_table(metadata_path, dtype="string")
            sample_col = config.get("sample_column") or metadata.columns[0]
            metadata[sample_col] = metadata[sample_col].astype(str)
            pca = pca.merge(metadata, left_on="sample_id", right_on=sample_col, how="left")
            requested = config.get("condition_column")
            if requested in pca.columns:
                color_col = requested
                pca[color_col] = pca[color_col].fillna("Unassigned").astype(str)
        condition_order = list(dict.fromkeys(pca[color_col].tolist())) if color_col else []
        fig = px.scatter(
            pca,
            x="PC1",
            y="PC2",
            color=color_col,
            color_discrete_sequence=PCA_GROUP_PALETTE,
            category_orders={color_col: condition_order} if color_col else None,
            text="sample_id",
            hover_data=list(pca.columns),
            labels={"PC1": f"PC1 ({explained[0] * 100:.1f}%)", "PC2": f"PC2 ({explained[1] * 100:.1f}%)"},
            title="Sample PCA",
        )
        for trace in fig.data:
            group_name = str(trace.name) if color_col else "All samples"
            trace.update(
                textposition="top center",
                marker={"size": point_size + 2},
                legendgroup=group_name,
                meta={"bra_pca_group": group_name},
            )
        fig.update_layout(meta={"bra_kind": "sample_pca_2d"})
        write_plot(fig, output_dir / "pca_interactive.html")
        created.append("pca_interactive.html")

    return list(dict.fromkeys(created))


def circular_plot(config: dict) -> str:
    output_dir = Path(config["output_dir"])
    result_path = config.get("result_file") or str(output_dir / "differential_expression.tsv")
    result = normalize_id_column(read_table(result_path, dtype={"gene_id": "string"}))
    lfc_col = first_existing(result, ["log2FoldChange", "logFC", "log2fc"])
    padj_col = first_existing(result, ["padj", "FDR", "adj.P.Val", "pvalue", "PValue", "P.Value"])
    if not lfc_col:
        raise ValueError("A log2-fold-change column is required for a circular plot.")
    result[lfc_col] = pd.to_numeric(result[lfc_col], errors="coerce").fillna(0.0)
    if padj_col:
        result[padj_col] = pd.to_numeric(result[padj_col], errors="coerce")
    else:
        result["padj"] = np.nan
        padj_col = "padj"

    annotation_path = config.get("annotation_file")
    if annotation_path and os.path.exists(annotation_path):
        ann = normalize_id_column(read_table(annotation_path, dtype={"gene_id": "string"}))
        start_col = first_existing(ann, ["start", "Start", "gene_start"])
        end_col = first_existing(ann, ["end", "End", "gene_end"])
        seq_col = first_existing(ann, ["seqid", "contig", "chromosome", "sequence"])
        if (not start_col or not end_col) and Path(annotation_path).parent.joinpath("features.saf").is_file():
            saf = normalize_id_column(read_table(str(Path(annotation_path).parent / "features.saf"), dtype={"gene_id": "string", "GeneID": "string"}))
            saf_seq = first_existing(saf, ["Chr", "seqid", "contig", "chromosome", "sequence"])
            saf_start = first_existing(saf, ["Start", "start", "gene_start"])
            saf_end = first_existing(saf, ["End", "end", "gene_end"])
            saf_strand = first_existing(saf, ["Strand", "strand"])
            if saf_seq and saf_start and saf_end:
                ann = saf
                seq_col, start_col, end_col = saf_seq, saf_start, saf_end
                if saf_strand:
                    ann = ann.rename(columns={saf_strand: "strand"})
        if start_col and end_col:
            ann[start_col] = pd.to_numeric(ann[start_col], errors="coerce")
            ann[end_col] = pd.to_numeric(ann[end_col], errors="coerce")
            ann["midpoint"] = (ann[start_col] + ann[end_col]) / 2.0
            if not seq_col:
                ann["seqid"] = "genome"
                seq_col = "seqid"
            ann = ann.sort_values([seq_col, "midpoint"]).copy()
            offsets: dict[str, float] = {}
            current = 0.0
            gap = max(1.0, ann["midpoint"].max() * 0.015)
            for seq_id, group in ann.groupby(seq_col, sort=False):
                offsets[str(seq_id)] = current
                current += float(group[end_col].max()) + gap
            ann["linear_position"] = [offsets[str(seq)] + pos for seq, pos in zip(ann[seq_col], ann["midpoint"])]
            ann["linear_start"] = [offsets[str(seq)] + pos for seq, pos in zip(ann[seq_col], ann[start_col])]
            ann["linear_end"] = [offsets[str(seq)] + pos for seq, pos in zip(ann[seq_col], ann[end_col])]
            total = max(float(ann["linear_end"].max()), 1.0)
            ann["theta"] = ann["linear_position"] / total * 360.0
            ann["theta_start"] = ann["linear_start"] / total * 360.0
            ann["theta_end"] = ann["linear_end"] / total * 360.0
            strand_col = first_existing(ann, ["strand", "Strand", "orientation"])
            merge_columns = ["gene_id", "theta", "theta_start", "theta_end", seq_col, start_col, end_col]
            if strand_col and strand_col not in merge_columns:
                merge_columns.append(strand_col)
            merged = result.merge(ann[merge_columns], on="gene_id", how="left")
        else:
            raise ValueError("Circos requires genomic start/end coordinates; RNA Processing should supply gene_coordinates.tsv or features.saf.")
    else:
        raise ValueError("Circos requires a gene-coordinate table. Use gene_coordinates.tsv from RNA Processing.")

    merged = merged.dropna(subset=["theta"]).copy()
    max_abs = max(float(np.nanmax(np.abs(merged[lfc_col].to_numpy()))) if len(merged) else 1.0, 1.0)
    baseline = max_abs + 1.5
    merged["radius"] = baseline + merged[lfc_col]
    merged["significance"] = safe_neg_log10(merged[padj_col])
    hover = ["gene_id", lfc_col, padj_col, seq_col]
    if start_col and end_col:
        hover.extend([start_col, end_col])
    custom = merged[hover].astype(str).to_numpy()
    hover_template = "Gene %{customdata[0]}<br>log₂ FC %{customdata[1]}<br>Adjusted p %{customdata[2]}<br>Sequence %{customdata[3]}"
    if start_col and end_col:
        hover_template += "<br>Start %{customdata[4]}<br>End %{customdata[5]}"
    hover_template += "<extra></extra>"
    fig = go.Figure()
    fig.add_trace(
        go.Scatterpolar(
            theta=np.linspace(0, 360, 361),
            r=np.repeat(baseline, 361),
            mode="lines",
            line={"width": 1.4, "color": "#68756d"},
            hoverinfo="skip",
            name="log₂ FC = 0",
        )
    )
    # Signed radial DE bars make up/down direction visible without conflating it with genomic strand.
    up_theta: list[float | None] = []
    up_r: list[float | None] = []
    down_theta: list[float | None] = []
    down_r: list[float | None] = []
    for angle, value in zip(merged["theta"], merged[lfc_col]):
        target = baseline + float(value)
        if float(value) >= 0:
            up_theta.extend([float(angle), float(angle), None]); up_r.extend([baseline, target, None])
        else:
            down_theta.extend([float(angle), float(angle), None]); down_r.extend([baseline, target, None])
    fig.add_trace(go.Scatterpolar(theta=up_theta, r=up_r, mode="lines", line={"color": "#e34a42", "width": 2}, name="Upregulated", hoverinfo="skip"))
    fig.add_trace(go.Scatterpolar(theta=down_theta, r=down_r, mode="lines", line={"color": "#3f78c5", "width": 2}, name="Downregulated", hoverinfo="skip"))

    strand_col = first_existing(merged, ["strand", "Strand", "orientation"])
    if strand_col and "theta_start" in merged.columns and "theta_end" in merged.columns:
        inner = max(0.45, baseline - max_abs - 0.55)
        plus_theta: list[float | None] = []; plus_r: list[float | None] = []
        minus_theta: list[float | None] = []; minus_r: list[float | None] = []
        for row in merged.itertuples(index=False):
            strand = str(getattr(row, strand_col))
            a = float(getattr(row, "theta_start")); b = float(getattr(row, "theta_end"))
            if strand == "+":
                plus_theta.extend([a, b, None]); plus_r.extend([inner + 0.12, inner + 0.12, None])
            elif strand == "-":
                minus_theta.extend([a, b, None]); minus_r.extend([inner, inner, None])
        if plus_theta:
            fig.add_trace(go.Scatterpolar(theta=plus_theta, r=plus_r, mode="lines", line={"color": "#3b7f5f", "width": 5}, name="+ strand genes", hoverinfo="skip"))
        if minus_theta:
            fig.add_trace(go.Scatterpolar(theta=minus_theta, r=minus_r, mode="lines", line={"color": "#7653a6", "width": 5}, name="− strand genes", hoverinfo="skip"))

    fig.add_trace(
        go.Scatterpolar(
            theta=merged["theta"],
            r=merged["radius"],
            mode="markers",
            marker={
                "size": np.clip(4 + merged["significance"] * 0.7, 4, 12),
                "color": np.where(merged[lfc_col] >= 0, "#e34a42", "#3f78c5"),
                "opacity": 0.82,
                "line": {"width": 0.4, "color": "#ffffff"},
            },
            customdata=custom,
            hovertemplate=hover_template,
            name="Genes",
            showlegend=False,
        )
    )
    fig.update_layout(
        title="Interactive Circos-style differential-expression plot",
        polar={
            "radialaxis": {"visible": False},
            "angularaxis": {"direction": "clockwise", "rotation": 90, "showticklabels": False},
        },
        showlegend=True,
    )
    output_file = Path(config.get("output_file") or (output_dir / "circular_genome_interactive.html"))
    write_plot(fig, output_file)
    return str(output_file)


def gene_range_plot(config: dict) -> str:
    output_dir = Path(config["output_dir"])
    normalized_path = config.get("normalized_file") or str(output_dir / "normalized_counts.tsv")
    normalized = normalize_id_column(read_table(normalized_path, dtype={"gene_id": "string"})).set_index("gene_id")
    normalized = normalized.apply(pd.to_numeric, errors="coerce").fillna(0.0)
    genes = list(normalized.index.astype(str))

    def resolve(value: str | int | None, default: int) -> int:
        if value is None or str(value).strip() == "":
            return default
        text = str(value).strip()
        try:
            index = int(text)
            return max(0, min(len(genes) - 1, index - 1))
        except ValueError:
            if text not in genes:
                raise ValueError(f"Gene '{text}' was not found in the normalized matrix.")
            return genes.index(text)

    start = resolve(config.get("start_gene"), 0)
    end = resolve(config.get("end_gene"), min(9, len(genes) - 1))
    if end < start:
        start, end = end, start
    if end - start + 1 > 100:
        raise ValueError("The interactive gene-range bar plot is limited to 100 genes per view.")
    selected = normalized.iloc[start : end + 1]
    transformed = np.log2(selected + 1.0)
    mode = config.get("aggregation", "condition_mean")
    metadata_path = config.get("metadata_file")
    condition_col = config.get("condition_column")
    sample_col = config.get("sample_column")

    if mode == "condition_mean" and metadata_path and os.path.exists(metadata_path):
        metadata = read_table(metadata_path, dtype="string")
        if not sample_col:
            sample_col = metadata.columns[0]
        if not condition_col or condition_col not in metadata.columns:
            condition_col = metadata.columns[1] if len(metadata.columns) > 1 else sample_col
        metadata[sample_col] = metadata[sample_col].astype(str)
        available = [sample for sample in transformed.columns.astype(str) if sample in set(metadata[sample_col])]
        if not available:
            raise ValueError("No expression-matrix samples match the selected metadata sample-ID column.")
        long = transformed[available].reset_index().melt(id_vars="gene_id", var_name="sample_id", value_name="log2_expression")
        long = long.merge(metadata[[sample_col, condition_col]], left_on="sample_id", right_on=sample_col, how="left")
        plot_data = (
            long.groupby(["gene_id", condition_col], as_index=False)["log2_expression"]
            .agg(log2_expression="mean", standard_deviation="std", replicate_count="size")
        )
        plot_data["standard_deviation"] = plot_data["standard_deviation"].fillna(0.0)
        series_col = condition_col
        error_column = "standard_deviation"
        title = f"Genes {start + 1} to {end + 1}: mean expression by condition"
    else:
        plot_data = transformed.reset_index().melt(id_vars="gene_id", var_name="sample_id", value_name="log2_expression")
        series_col = "sample_id"
        error_column = None
        title = f"Genes {start + 1} to {end + 1}: expression by sample"

    fig = px.bar(
        plot_data,
        x="gene_id",
        y="log2_expression",
        color=series_col,
        error_y=error_column,
        barmode="group",
        hover_data=list(plot_data.columns),
        labels={"gene_id": "Gene", "log2_expression": "log₂ normalized expression + 1"},
        title=title,
    )
    fig.update_xaxes(categoryorder="array", categoryarray=list(selected.index.astype(str)))
    output_file = Path(config.get("output_file") or (output_dir / f"gene_range_{start + 1}_{end + 1}.html"))
    write_plot(fig, output_file)
    return str(output_file)


def parse_gene_set(value: object) -> set[str]:
    if value is None or (isinstance(value, float) and np.isnan(value)):
        return set()
    text = str(value).replace("/", ",").replace(";", ",")
    return {item.strip() for item in text.split(",") if item.strip()}



def _split_gene_values(value: object) -> list[str]:
    if value is None or (isinstance(value, float) and np.isnan(value)):
        return []
    return [item.strip() for item in re.split(r"[,;/|]+", str(value)) if item.strip()]


def _read_flexible_table(path: str | os.PathLike[str]) -> pd.DataFrame:
    source = Path(path)
    suffix = source.suffix.lower()
    if suffix in {".xlsx", ".xlsm"}:
        with pd.ExcelFile(source, engine="openpyxl") as book:
            return read_result_sheet(book, sheet_name=0)
    return read_table(str(source))


def _gsea_running_profile(metrics: np.ndarray, hit_mask: np.ndarray, exponent: float, score_type: str) -> tuple:
    """Native fgsea weighted walk; extrema include the position BEFORE each hit."""
    n, m = len(metrics), int(hit_mask.sum())
    if not 0 < m < n:
        raise ValueError("Running ES is undefined for no hits or all ranks hit")
    weights = np.abs(metrics[hit_mask]) ** exponent
    total = float(weights.sum())
    if not np.isfinite(total):
        raise ValueError("Non-finite weighted hit sum")
    increments = weights / total if total > 0 else np.full(m, 1 / m)
    positions = np.flatnonzero(hit_mask) + 1
    tops = np.cumsum(increments) - (positions - np.arange(1, m + 1)) / (n - m)
    bottoms = tops - increments
    high, low = float(tops.max()), float(bottoms.min())
    tied = score_type == "std" and high == -low
    es = 0.0 if tied else high if score_type == "pos" or (score_type == "std" and high > -low) else low
    peak_rank = None if tied else int(positions[np.argmax(tops)]) if es == high else int(positions[np.argmin(bottoms)] - 1)
    steps = np.full(n, -1 / (n - m))
    steps[hit_mask] = increments
    return np.cumsum(steps), es, peak_rank


def _prepare_ranked_enrichment(config: dict, enrichment_result: pd.DataFrame, output_dir: Path | None = None) -> dict:
    """Use ONLY authoritative native inputs; never guess a rank order from DE files."""
    root = output_dir or Path(str(config.get("output_dir", "")))
    method = str(config.get("enrichment_method", config.get("method", ""))).strip().lower()
    ranked = method in {"fgsea", "gsea", "clusterprofiler_gsea"} or {"NES", "enrichmentScore"}.issubset(enrichment_result.columns)
    prepared = {"terms": [], "all_terms": [], "validation": [], "reason": "", "provenance": {}, "mode": "ranked" if ranked else "ora"}
    def cached(name: str) -> Path:
        candidates = [root / name, root / "Intermediate files" / name]
        for folder in (root, root / "Intermediate files", root / "Intermediate files" / "Provenance", root / "Intermediate files" / "Supporting files"):
            candidates.extend([folder / name, folder / name.replace("_", " ")])
        candidates += list((root / "Figures").glob("*/" + name)) if (root / "Figures").is_dir() else []
        return next((p for p in candidates if p.is_file()), root / name)
    try:
        if not {"NES", "enrichmentScore"}.issubset(enrichment_result.columns):
            raise ValueError("Ranked enrichment was selected, but native GSEA results are missing or failed. Check the analysis log and native rank/hit exports." if ranked else "This run used ORA/topGO; running enrichment scores do not apply to a thresholded gene list.")
        provenance = json.loads(cached("gsea_display_provenance.json").read_text(encoding="utf-8"))
        if provenance.get("schema") != 1 or provenance.get("status") != "complete" or provenance.get("engine") not in {"fgsea", "clusterProfiler"}:
            raise ValueError("Successful native ranked GSEA input provenance is unavailable.")
        if provenance.get("full_eligible_ranked_list") is not True or provenance.get("rank_metric_is_signed") is not True:
            raise ValueError("A certified complete eligible SIGNED native ranked vector is required.")
        hashes = {str(key).replace("\\", "/").split("/")[-1]: value for key, value in provenance.get("input_md5", {}).items()}
        for name in ("gsea_ranked_metric.tsv", "gsea_pathway_hits.tsv"):
            if hashlib.md5(cached(name).read_bytes()).hexdigest() != hashes.get(name):
                raise ValueError(f"Native input integrity mismatch: {name}")
        rank_frame = read_result_table(cached("gsea_ranked_metric.tsv"), dtype={"gene_id": str}, float_precision="round_trip")
        hits = read_result_table(cached("gsea_pathway_hits.tsv"), dtype={"gene_id": str, "term_id": str})
        if not {"rank", "gene_id", "ranking_metric"}.issubset(rank_frame) or not {"term_id", "gene_id", "rank"}.issubset(hits):
            raise ValueError("Native ranked input columns are missing")
        genes = rank_frame["gene_id"].to_numpy()
        metrics = pd.to_numeric(rank_frame["ranking_metric"], errors="raise").to_numpy(dtype=float)
        n = len(rank_frame)
        if n < 2 or n != provenance.get("rank_count") or pd.isna(genes).any() or len(set(genes)) != n or any(not str(g).strip() for g in genes):
            raise ValueError("Native ranked IDs/count are invalid or duplicated")
        if not np.isfinite(metrics).all() or not np.all(metrics[:-1] >= metrics[1:]) or not np.array_equal(rank_frame["rank"], np.arange(1, n + 1)):
            raise ValueError("Native rank order/metric is invalid; it will not be resorted")
        exponent, score_type = float(provenance["gseaParam"]), str(provenance["scoreType"])
        if not np.isfinite(exponent) or exponent < 0 or score_type not in {"std", "pos", "neg"}:
            raise ValueError("Unsupported native weighting/score type")
        hit_ranks = pd.to_numeric(hits["rank"], errors="raise").to_numpy(dtype=float)
        if not np.isfinite(hit_ranks).all() or not np.all(hit_ranks == np.floor(hit_ranks)) or (hit_ranks < 1).any() or (hit_ranks > n).any():
            raise ValueError("Native hit ranks are invalid")
        if not np.array_equal(genes[hit_ranks.astype(int) - 1], hits["gene_id"].to_numpy()) or hits.duplicated(["term_id", "rank"]).any():
            raise ValueError("Native hit rank/ID mismatch or duplicate")
        prepared.update(rank_frame=rank_frame, provenance=provenance, metric_name=str(provenance["rank_metric"]))
        ordered = enrichment_result.copy()
        ordered["_padj"] = pd.to_numeric(ordered.get("p.adjust"), errors="coerce")
        ordered["_abs_nes"] = pd.to_numeric(ordered["NES"], errors="coerce").abs()
        ordered = ordered.sort_values(["_padj", "_abs_nes"], ascending=[True, False], kind="stable")
        id_col = first_existing(ordered, ["ID", "term_id", "pathway", "pathway_id"])
        if not id_col:
            raise ValueError("Native result term ID is missing")
        limit = max(1, min(20, int(config.get("gsea_profile_terms", 10))))
        for _, row in ordered.drop_duplicates(id_col).iterrows():
            term_id = str(row[id_col])
            validation = {"term_id": term_id, "status": "unavailable", "reason": "", "gseaParam": exponent, "scoreType": score_type, "ES_tolerance": 1e-6}
            try:
                indices = hits.loc[hits["term_id"].eq(term_id), "rank"].astype(int).to_numpy() - 1
                mask = np.zeros(n, dtype=bool); mask[indices] = True
                if "setSize" in row and int(row["setSize"]) != len(indices):
                    raise ValueError("Native pathway size differs from exported hit count")
                running, derived_es, peak_rank = _gsea_running_profile(metrics, mask, exponent, score_type)
                native_es = float(row["enrichmentScore"])
                validation.update(native_ES=native_es, derived_ES=derived_es, hit_count=len(indices))
                # Absolute 1e-6 covers native TSV/summation roundoff, not biological differences.
                if not np.isfinite(native_es) or abs(derived_es - native_es) > 1e-6:
                    raise ValueError("Signed running ES does not agree with the native result")
                leading_col = first_existing(ordered, ["leadingEdge", "leading_edge", "core_enrichment"])
                leading = _split_gene_values(row.get(leading_col)) if leading_col else []
                members = genes[mask].tolist()
                if any(gene not in members for gene in leading):
                    raise ValueError("Native leading edge contains genes outside the exported pathway")
                validation["status"] = "complete"
                prepared["all_terms"].append({"term_id": term_id, "description": str(row.get("Description", term_id)),
                        "source": str(row.get("source", config.get("annotation_source", "Custom"))),
                        "ES": native_es, "NES": float(row["NES"]), "pvalue": float(row.get("pvalue", np.nan)),
                        "padj": float(row.get("p.adjust", np.nan)), "running": running, "hit_mask": mask,
                        "peak_rank": peak_rank, "peak_index": peak_rank - 1 if peak_rank else None,
                        "genes": members, "leading_edge": leading, "set_size": len(indices)})
                if len(prepared["terms"]) < limit:
                    prepared["terms"].append(prepared["all_terms"][-1])
            except (ValueError, TypeError, OverflowError) as error:
                validation["reason"] = str(error)
            prepared["validation"].append(validation)
        if not prepared["terms"]:
            prepared["reason"] = "No consistent native GSEA profiles are available; see gsea_profile_validation.tsv."
    except (OSError, ValueError, KeyError, TypeError) as error:
        prepared["reason"] = str(error)
    return prepared


def _write_ranked_enrichment_tables(prepared: dict, enrichment_result: pd.DataFrame, output_dir: Path) -> None:
    rank_frame = prepared["rank_frame"].copy()
    # R owns gsea_ranked_metric.tsv; do not rewrite its bytes/provenance in Python.

    profile_rows: list[dict] = []
    n = len(rank_frame)
    genes = rank_frame["gene_id"].astype(str).to_numpy()
    metrics = rank_frame["ranking_metric"].to_numpy(dtype=float)
    for term in prepared["terms"]:
        running = term["running"]
        for index in range(n):
            profile_rows.append(
                {
                    "term_id": term["term_id"],
                    "description": term["description"],
                    "source": term["source"],
                    "rank": int(index + 1),
                    "gene_id": genes[index],
                    "ranking_metric": float(metrics[index]),
                    "running_enrichment_score": float(running[index]),
                    "is_gene_set_hit": int(term["hit_mask"][index]),
                    "is_es_extremum": int(index == term["peak_index"]),
                    "ES": term["ES"],
                    "NES": term["NES"],
                    "pvalue": term["pvalue"],
                    "p.adjust": term["padj"],
                }
            )
    pd.DataFrame(profile_rows).to_csv(output_dir / "gsea_running_score_profiles.tsv", sep="\t", index=False)

    leading_col = first_existing(enrichment_result, ["leadingEdge", "leading_edge", "core_enrichment"])
    term_col = first_existing(enrichment_result, ["ID", "term_id", "pathway", "pathway_id"])
    if leading_col and term_col:
        leading_rows: list[dict] = []
        for _, row in enrichment_result.iterrows():
            genes_list = _split_gene_values(row.get(leading_col))
            for order, gene in enumerate(genes_list, start=1):
                leading_rows.append(
                    {
                        "term_id": str(row.get(term_col, "")),
                        "description": str(row.get("Description", row.get(term_col, ""))),
                        "gene_id": gene,
                        "leading_edge_order": order,
                        "NES": row.get("NES", ""),
                        "p.adjust": row.get("p.adjust", ""),
                    }
                )
        if leading_rows:
            pd.DataFrame(leading_rows).to_csv(output_dir / "leading_edge_genes.tsv", sep="\t", index=False)


def _rank_metric_traces(rank_frame: pd.DataFrame) -> list[go.Scattergl]:
    x = np.arange(1, len(rank_frame) + 1)
    y = rank_frame["ranking_metric"].to_numpy(dtype=float)
    return [
        go.Scattergl(x=x, y=y, mode="lines", fill="tozeroy", line={"width": 1, "color": "#777777"}, fillcolor="rgba(119,119,119,0.45)", name="Signed ranked metric", meta={"bra_role": "gsea_rank_metric"},
            customdata=rank_frame["gene_id"].to_numpy(), hovertemplate="%{customdata}<br>Rank %{x}<br>Metric %{y:.6g}<extra></extra>"),
    ]


def gsea_supplemental_plots(config: dict, enrichment_result: pd.DataFrame, output_dir: Path) -> list[str]:
    prepared = _prepare_ranked_enrichment(config, enrichment_result, output_dir)
    pd.DataFrame(prepared["validation"], columns=["term_id", "status", "reason", "native_ES", "derived_ES", "hit_count", "gseaParam", "scoreType", "ES_tolerance"]).to_csv(
        output_dir / "gsea_profile_validation.tsv", sep="\t", index=False)
    (output_dir / "gsea_profile_validation.json").write_text(json.dumps({"status": "complete" if prepared["terms"] else "unavailable",
        "reason": prepared["reason"], "native_provenance": prepared["provenance"], "ES_tolerance": 1e-6}, indent=2), encoding="utf-8")
    if not prepared["terms"]:
        message = html.escape(prepared["reason"])
        status = "not_applicable" if prepared["mode"] == "ora" else "unavailable"
        heading = "GSEA requires ranked enrichment" if status == "not_applicable" else "GSEA profile unavailable"
        capabilities = json.dumps({"plotly": False, "htmlOnly": True, "gseaUnavailable": True, "status": status,
            **{key: False for key in ("selectionInfo", "labels", "gridlines", "axisTitles", "axisSpacing", "primaryColorVisible", "secondaryColorVisible", "tertiaryColorVisible", "gradientPalette")}, "exportFormats": ["html"]})
        (output_dir / "gsea_term_profiles_interactive.html").write_text(
            f'<!doctype html><html><meta charset="utf-8"><body style="font:14px Segoe UI,sans-serif;color:#284a35;margin:0;padding:18px;max-width:760px;box-sizing:border-box"><h2 style="font-size:18px;margin:0 0 12px">{heading}</h2><p>{message}</p>'
            '<p>In the Functional input GUI, open <b>3. Functional enrichment method and annotation columns</b>, select <b>Also run ranked GSEA alongside ORA</b> with ORA, or choose a ranked method directly. Supply a <b>complete eligible signed ranking</b> (for example, the DE <code>stat</code> column). Run only when you intend to perform ranked analysis.</p>'
            '<p>No curve is inferred from ORA p-values, thresholded genes or incomplete legacy exports. Other Functional plots and the linked result sheet remain available.</p>'
            f'<script>window.parent.postMessage({{type:"bra-specialized-ready",capabilities:{capabilities}}},"*");</script></body></html>', encoding="utf-8")
        pd.DataFrame(columns=["term_id", "rank", "gene_id", "running_enrichment_score"]).to_csv(output_dir / "gsea_running_score_profiles.tsv", sep="\t", index=False)
        return ["gsea_term_profiles_interactive.html"] + _gsea_native_summary_plots(enrichment_result, output_dir)
    _write_ranked_enrichment_tables(prepared, enrichment_result, output_dir)
    rank_frame, terms = prepared["rank_frame"], prepared["terms"]
    ranks = np.arange(1, len(rank_frame) + 1)
    metric_name = prepared["metric_name"]

    def payload(term: dict) -> list:
        return ["BRA_SELECTION", term["term_id"], term["description"], "/".join(term["genes"]),
            term["ES"], term["NES"], term["pvalue"], term["padj"], term["set_size"], "/".join(term["leading_edge"])]
    def title(term: dict) -> str:
        return (f"{_wrap_plot_label(html.escape(term['description']), 48)} ({html.escape(term['term_id'])})<br>"
            f"<sup>ES {term['ES']:.4g} · NES {term['NES']:.4g} · p {term['pvalue']:.4g} · FDR {term['padj']:.4g} · size {term['set_size']}</sup>")
    def es_trace(term: dict, visible: bool = True, color: str = "#238b45") -> go.Scattergl:
        # Shared trace payload avoids repeating the whole gene set at EVERY rank.
        custom = [["BRA_SELECTION", term["term_id"], term["description"], ""]] * (len(ranks) + 1)
        return go.Scattergl(x=np.concatenate(([0], ranks)), y=np.concatenate(([0.0], term["running"])), mode="lines", visible=visible,
            name=f"{term['term_id']} · {term['description'][:42]}", line={"width": 2.3, "color": color},
            meta={"bra_role": "gsea_es", "bra_selection": payload(term)}, customdata=custom,
            hovertemplate=f"Rank %{{x}}<br>Running ES %{{y:.6g}}<br>Native ES {term['ES']:.6g}<br>NES {term['NES']:.6g}<br>p {term['pvalue']:.4g}<br>FDR {term['padj']:.4g}<br>Size {term['set_size']}<extra>%{{customdata[1]}}</extra>")
    def hit_trace(term: dict, visible: bool = True, lane: int = 1) -> go.Scattergl:
        hit_ranks = ranks[term["hit_mask"]]
        custom = [["BRA_SELECTION", term["term_id"], term["description"], gene] for gene in term["genes"]]
        return go.Scattergl(x=hit_ranks, y=np.full(len(hit_ranks), lane), mode="markers", visible=visible, showlegend=False,
            marker={"symbol": "line-ns-open", "size": 13, "color": "#000000", "line": {"width": 1.1, "color": "#000000"}},
            name="Gene-set hits", meta={"bra_role": "gsea_hits", "bra_selection": payload(term)}, customdata=custom,
            hovertemplate="%{customdata[3]}<br>Hit at rank %{x}<extra></extra>")

    fig = make_subplots(rows=3, cols=1, shared_xaxes=True, vertical_spacing=0.035, row_heights=[0.43, 0.14, 0.43])
    for trace in _rank_metric_traces(rank_frame):
        fig.add_trace(trace, row=3, col=1)
    term_indices = []
    for index, term in enumerate(terms):
        indices = []
        fig.add_trace(es_trace(term, index == 0), row=1, col=1); indices.append(len(fig.data) - 1)
        fig.add_trace(hit_trace(term, index == 0), row=2, col=1); indices.append(len(fig.data) - 1)
        peak = term["peak_rank"]
        fig.add_trace(go.Scattergl(x=[] if peak is None else [peak], y=[] if peak is None else [term["ES"]], mode="markers", visible=index == 0,
            name="Signed ES extremum", marker={"size": 8, "color": "#238b45"}, meta={"bra_role": "gsea_extremum", "bra_selection": payload(term)},
            customdata=[["BRA_SELECTION", term["term_id"], term["description"], ""]],
            hovertemplate="Signed ES %{y:.6g}<br>Rank %{x}<extra></extra>"), row=1, col=1)
        indices.append(len(fig.data) - 1); term_indices.append(indices)
    selector_options = []
    for index, term in enumerate(terms):
        visible = [False] * len(fig.data); visible[0] = True
        for trace_index in term_indices[index]:
            visible[trace_index] = True
        selector_options.append({"id": term['term_id'], "label": f"{term['term_id']} · {term['description']}",
                                 "header": title(term), "visible": visible})
    fig.update_layout(title={"text": ""},
        meta={"bra_kind": "gsea_profile", "bra_rank_metric": metric_name, "bra_native_gsea": prepared["provenance"],
              "bra_gsea_options": selector_options},
        showlegend=False, height=860, margin={"t": 18, "b": 65, "l": 95, "r": 30})
    fig.update_yaxes(title_text="Enrichment score (ES)", row=1, col=1, zeroline=True, zerolinecolor="#555555")
    fig.update_yaxes(title_text="Gene-set hits", row=2, col=1, showticklabels=False, range=[0, 2])
    fig.update_yaxes(title_text=f"Signed metric · {metric_name}", row=3, col=1, zeroline=True, zerolinecolor="#555555")
    fig.update_xaxes(title_text="Rank in ordered dataset", row=3, col=1)
    fig.update_yaxes(title_standoff=12, title_font_size=12, tickfont_size=11, automargin=True)

    overlay_terms = terms[:5]
    multi = make_subplots(rows=3, cols=1, shared_xaxes=True, vertical_spacing=.035, row_heights=[.43, .18, .39])
    for index, term in enumerate(overlay_terms):
        multi.add_trace(es_trace(term, color=px.colors.qualitative.Dark24[index]), row=1, col=1)
    for lane, term in enumerate(overlay_terms, start=1):
        hits = hit_trace(term, lane=lane)
        hits.update(marker_color=px.colors.qualitative.Dark24[lane-1], marker_line_color=px.colors.qualitative.Dark24[lane-1])
        multi.add_trace(hits, row=2, col=1)
    for trace in _rank_metric_traces(rank_frame):
        multi.add_trace(trace, row=3, col=1)
    catalog = [{"id": term["term_id"], "label": term["description"], "genes": "/".join(term["genes"]),
                "es": term["ES"], "nes": term["NES"], "pvalue": term["pvalue"], "padj": term["padj"],
                "count": term["set_size"], "leading_edge": "/".join(term["leading_edge"]),
                "significance": "Significant" if term["padj"] <= .05 else "Not significant",
                "running": term["running"].tolist(), "hit_ranks": ranks[term["hit_mask"]].tolist()}
               for term in prepared["all_terms"]]
    fig.update_layout(meta={**dict(fig.layout.meta), "bra_enrichment_term_catalog": catalog, "bra_gsea_ranks": ranks.tolist(), "bra_gsea_palette": px.colors.qualitative.Dark24})
    write_plot(fig, output_dir / "gsea_term_profiles_interactive.html")
    multi.update_layout(title={"text": ""}, height=850,
        meta={"bra_kind": "gsea_multi", "bra_enrichment_term_catalog": catalog,
              "bra_auto_term_ids": [term["term_id"] for term in overlay_terms],
              "bra_visible_terms": [term["term_id"] for term in overlay_terms], "bra_manual_term_limit": 20,
              "bra_significance_cutoff": .05, "bra_gsea_ranks": ranks.tolist(), "bra_gsea_palette": px.colors.qualitative.Dark24},
        showlegend=False, margin={"t": 18, "b": 65, "l": 95, "r": 30})
    multi.update_xaxes(domain=[0, 1])
    multi.update_yaxes(title_text="Enrichment score (ES)", row=1, col=1, zeroline=True, zerolinecolor="#555555")
    multi.update_yaxes(title_text="Gene-set hits", row=2, col=1, tickmode="array", tickvals=list(range(1, len(overlay_terms) + 1)), ticktext=[f'<span style="color:{px.colors.qualitative.Dark24[index]}">{term["term_id"]}</span>' for index, term in enumerate(overlay_terms)])
    multi.update_yaxes(title_text=f"Signed metric · {metric_name}", row=3, col=1, zeroline=True, zerolinecolor="#555555")
    multi.update_xaxes(title_text="Rank in ordered dataset", row=3, col=1)
    write_plot(multi, output_dir / "gsea_multi_term_running_score_interactive.html")
    return ["gsea_term_profiles_interactive.html", "gsea_multi_term_running_score_interactive.html"] + _gsea_native_summary_plots(enrichment_result, output_dir, {term["term_id"]: term["genes"] for term in prepared["all_terms"]})


def _gsea_native_summary_plots(enrichment_result: pd.DataFrame, output_dir: Path,
                               term_members: dict[str, list[str]] | None = None) -> list[str]:
    # Native ES/NES summaries do not depend on reconstruction success.
    created = []
    if not {"NES", "enrichmentScore", "pvalue"}.issubset(enrichment_result):
        return created

    catalog = []
    for _, row in enrichment_result.iterrows():
        term = str(row.get("ID", row.get("term_id", "")))
        genes = list((term_members or {}).get(term, []))
        catalog.append({"term_id": term, "Description": str(row.get("Description", term)),
                        "ES": row["enrichmentScore"], "NES": row["NES"], "pvalue": row["pvalue"],
                        "p.adjust": row.get("p.adjust", row.get("padj", row.get("FDR", None))),
                        "genes": genes, "membership": f"{len(genes)} native member genes" if genes else "Unavailable — term details only"})

    es = pd.to_numeric(enrichment_result["enrichmentScore"], errors="coerce").dropna().to_numpy(dtype=float)
    if len(es):
        bins = min(40, max(8, int(round(math.sqrt(len(es))))))
        counts, edges = np.histogram(es, bins=bins)
        centers = (edges[:-1] + edges[1:]) / 2
        global_es = go.Figure(go.Scatter(x=centers, y=counts, mode="lines+markers", line={"width": 2, "color": "#238b45"}, marker={"color": "#238b45"}, hovertemplate="ES %{x:.4g}<br>Gene sets %{y}<extra></extra>"))
        bin_terms = [[] for _ in counts]
        for row in catalog:
            value = pd.to_numeric(row["ES"], errors="coerce")
            if pd.notna(value):
                index = int(np.clip(np.searchsorted(edges, value, side="right") - 1, 0, len(counts) - 1))
                bin_terms[index].append(row["term_id"])
        global_es.update_layout(meta={"bra_kind": "gsea_global_es", "bra_gsea_term_catalog": catalog, "bra_gsea_bin_terms": bin_terms}, title={"text": "Global enrichment-score distribution", "x": 0.5}, xaxis={"title": "Enrichment score (ES)", "visible": True}, yaxis={"title": "Number of gene sets", "visible": True})
        write_plot(global_es, output_dir / "gsea_global_es_interactive.html")
        created.append("gsea_global_es_interactive.html")

    nes = pd.to_numeric(enrichment_result["NES"], errors="coerce")
    pvalue = pd.to_numeric(enrichment_result.get("pvalue"), errors="coerce")
    qvalue_col = first_existing(enrichment_result, ["qvalue", "p.adjust", "padj", "FDR"])
    qvalue = pd.to_numeric(enrichment_result[qvalue_col], errors="coerce") if qvalue_col else pd.Series(np.nan, index=enrichment_result.index)
    valid = nes.notna()
    if valid.any():
        custom = [["BRA_SELECTION", row["term_id"], row["Description"], "/".join(row["genes"]), row["ES"], row["NES"], row["pvalue"], row["p.adjust"]]
                  for row, keep in zip(catalog, valid) if keep]
        significance = go.Figure()
        significance.add_trace(go.Scatter(x=nes[valid], y=pvalue[valid], mode="markers", marker={"size": 7, "symbol": "circle", "color": "#111"}, name="Nominal P-value", hovertemplate="NES %{x:.4g}<br>Nominal p %{y:.4g}<extra></extra>"))
        significance.add_trace(go.Scatter(x=nes[valid], y=qvalue[valid], mode="markers", marker={"size": 7, "symbol": "circle", "color": "#e31a1c", "opacity": .75, "line": {"color": "#fff", "width": .6}}, name="FDR q-value", yaxis="y2", hovertemplate="NES %{x:.4g}<br>FDR q %{y:.4g}<extra></extra>"))
        significance.update_traces(customdata=custom, selected={"marker": {"size": 11}}, unselected={"marker": {"opacity": .25}})
        significance.update_layout(meta={"bra_kind": "gsea_nes_significance", "bra_gsea_term_catalog": catalog}, title={"text": "NES vs significance", "x": 0.5}, xaxis={"title": "NES", "visible": True}, yaxis={"title": "Nominal P-value", "range": [0, 1.05], "visible": True}, yaxis2={"title": "FDR q-value", "overlaying": "y", "side": "right", "range": [0, 1.05], "visible": True}, showlegend=True, legend={"orientation": "h", "x": 0, "y": 1.04, "xanchor": "left", "yanchor": "bottom", "font": {"size": 11}}, margin={"t": 85, "b": 58})
        write_plot(significance, output_dir / "gsea_nes_significance_interactive.html")
        created.append("gsea_nes_significance_interactive.html")
    return created


def _preferred_group_column(metadata: pd.DataFrame) -> str | None:
    lookup = {str(column).casefold(): str(column) for column in metadata.columns}
    for name in ("condition", "group", "treatment", "phenotype", "class"):
        if name in lookup:
            return lookup[name]
    return None


def network_module_expression_plots(config: dict, output_dir: Path) -> list[str]:
    """Add expression-pattern heatmap/trend summaries without altering network inference."""
    expression_path = output_dir / "network_expression_used.tsv"
    assignment_path = output_dir / "module_assignments.tsv"
    metadata_path = output_dir / "network_metadata_used.tsv"
    if not expression_path.is_file() or not assignment_path.is_file():
        return []
    expression = read_table(str(expression_path), dtype={"gene_id": "string"})
    assignments = read_table(str(assignment_path), dtype={"gene_id": "string", "module": "string"})
    if expression.empty or assignments.empty or "gene_id" not in expression.columns or not {"gene_id", "module"}.issubset(assignments.columns):
        return []
    assignments = assignments[["gene_id", "module"]].drop_duplicates("gene_id")
    merged = expression.merge(assignments, on="gene_id", how="inner")
    sample_cols = [column for column in expression.columns if column != "gene_id" and column in merged.columns]
    if len(sample_cols) < 2 or merged.empty:
        return []
    numeric = merged[sample_cols].apply(pd.to_numeric, errors="coerce")
    keep = numeric.notna().all(axis=1)
    merged = merged.loc[keep].reset_index(drop=True)
    numeric = numeric.loc[keep].reset_index(drop=True)
    if merged.empty:
        return []

    # GENIE3's Regulator/Target labels are node roles, not co-expression modules.
    module_values = merged["module"].astype(str)
    meaningful = [m for m in module_values.unique() if m not in {"Not.Correlated", "Predicted regulation", "Regulator", "Target"}]
    if not meaningful:
        return []
    module_mask = module_values.isin(meaningful)
    merged = merged.loc[module_mask].reset_index(drop=True)
    numeric = numeric.loc[module_mask].reset_index(drop=True)
    if merged.empty:
        return []

    means = numeric.mean(axis=1)
    stds = numeric.std(axis=1, ddof=0).replace(0, np.nan)
    z = numeric.sub(means, axis=0).div(stds, axis=0).replace([np.inf, -np.inf], np.nan).fillna(0.0)

    metadata = read_table(str(metadata_path), dtype="string") if metadata_path.is_file() else pd.DataFrame({"sample_id": sample_cols})
    sample_id_col = first_existing(metadata, ["sample_id", "sample", "Sample"]) or (str(metadata.columns[0]) if not metadata.empty else "sample_id")
    metadata[sample_id_col] = metadata[sample_id_col].astype(str)
    metadata = metadata.loc[metadata[sample_id_col].isin(sample_cols)].copy()
    group_col = _preferred_group_column(metadata)
    if group_col:
        group_order = {value: index for index, value in enumerate(pd.unique(metadata[group_col].astype(str)))}
        metadata["_group_order"] = metadata[group_col].astype(str).map(group_order)
        metadata["_sample_order"] = metadata[sample_id_col].map({sample: index for index, sample in enumerate(sample_cols)})
        metadata = metadata.sort_values(["_group_order", "_sample_order"])
        ordered_samples = [sample for sample in metadata[sample_id_col].astype(str) if sample in sample_cols]
        ordered_samples += [sample for sample in sample_cols if sample not in ordered_samples]
    else:
        ordered_samples = sample_cols
    z = z[ordered_samples]

    module_counts = merged["module"].astype(str).value_counts()
    def module_key(value: str) -> list[object]:
        return [int(part) if part.isdigit() else part.casefold() for part in re.split(r"(\d+)", str(value))]
    module_order = sorted(module_counts.index, key=module_key)
    # Sort genes inside each module by agreement with that module's mean profile.
    ordered_indices: list[int] = []
    for module in module_order:
        idx = merged.index[merged["module"].astype(str).eq(module)].to_numpy()
        block = z.loc[idx].to_numpy(dtype=float)
        centroid = block.mean(axis=0)
        centroid_norm = np.linalg.norm(centroid)
        if centroid_norm > 0:
            row_norm = np.linalg.norm(block, axis=1)
            score = np.divide(block @ centroid, row_norm * centroid_norm, out=np.zeros(len(idx)), where=(row_norm * centroid_norm) > 0)
            idx = idx[np.argsort(-score)]
        ordered_indices.extend(idx.tolist())

    display_limit = max(100, min(5000, int(config.get("module_heatmap_gene_limit", 2000))))
    if len(ordered_indices) > display_limit:
        selected_indices: list[int] = []
        total = sum(int(module_counts[m]) for m in module_order)
        for module in module_order:
            module_idx = [i for i in ordered_indices if str(merged.loc[i, "module"]) == module]
            quota = max(5, int(round(display_limit * len(module_idx) / max(1, total))))
            selected_indices.extend(module_idx[:quota])
        ordered_indices = selected_indices[:display_limit]
    display = merged.loc[ordered_indices, ["gene_id", "module"]].reset_index(drop=True)
    display_z = z.loc[ordered_indices, ordered_samples].reset_index(drop=True)

    z_table = pd.concat([display, display_z], axis=1)
    z_table.to_csv(output_dir / "module_expression_zscores.tsv", sep="\t", index=False)

    trend_rows: list[dict] = []
    metadata_lookup = metadata.set_index(sample_id_col) if not metadata.empty else pd.DataFrame()
    for module in module_order:
        idx = merged.index[merged["module"].astype(str).eq(module)]
        if not len(idx):
            continue
        block = z.loc[idx, ordered_samples]
        for sample in ordered_samples:
            row = {
                "module": module,
                "gene_count": int(len(idx)),
                "sample_id": sample,
                "mean_zscore": float(block[sample].mean()),
                "median_zscore": float(block[sample].median()),
            }
            if group_col and sample in metadata_lookup.index:
                value = metadata_lookup.loc[sample, group_col]
                if isinstance(value, pd.Series):
                    value = value.iloc[0]
                row["group"] = str(value)
            trend_rows.append(row)
    trends = pd.DataFrame(trend_rows)
    trends.to_csv(output_dir / "module_expression_trends.tsv", sep="\t", index=False)

    # Heatmap with module labels and top functional-enrichment terms aligned to each module.
    centers: dict[str, float] = {}
    boundaries: list[float] = []
    cursor = 0
    for module in module_order:
        count = int((display["module"].astype(str) == module).sum())
        if count <= 0:
            continue
        centers[module] = cursor + (count - 1) / 2
        cursor += count
        boundaries.append(cursor - 0.5)
    custom = np.empty((len(display), len(ordered_samples), 2), dtype=object)
    custom[:, :, 0] = np.repeat(display["gene_id"].astype(str).to_numpy()[:, None], len(ordered_samples), axis=1)
    custom[:, :, 1] = np.repeat(display["module"].astype(str).to_numpy()[:, None], len(ordered_samples), axis=1)
    heat = make_subplots(rows=1, cols=2, column_widths=[0.60, 0.40], horizontal_spacing=0.05)
    module_notes = []
    heat.add_trace(go.Heatmap(z=display_z.to_numpy(dtype=float), x=ordered_samples, y=np.arange(len(display)), customdata=custom, zmid=0, zmin=-4, zmax=4, colorscale="RdBu_r", colorbar={"title": {"text": "Z score", "side": "right"}, "x": 1.025, "xanchor": "left", "y": 0.50, "yanchor": "middle", "len": 0.72, "thickness": 16}, hovertemplate="<b>%{customdata[0]}</b><br>%{customdata[1]}<br>Sample %{x}<br>Z score %{z:.3f}<extra></extra>"), row=1, col=1)
    enrichment_path = output_dir / "network_module_go_enrichment.tsv"
    enrich = read_table(str(enrichment_path)) if enrichment_path.is_file() else pd.DataFrame()
    for module, center in centers.items():
        text = f"<b>{module}</b><br>{int(module_counts.get(module, 0))} genes"
        terms = []
        if not enrich.empty and "module" in enrich.columns:
            block = enrich.loc[enrich["module"].astype(str).eq(module)].copy()
            if "padj" in block.columns:
                block["_padj"] = pd.to_numeric(block["padj"], errors="coerce")
                block = block.sort_values(["_padj", "pvalue"] if "pvalue" in block.columns else ["_padj"]).head(3)
            else:
                block = block.head(3)
            terms = [str(value) for value in block.get("term_name", block.get("term_id", pd.Series(dtype=str))).tolist() if str(value).strip()]
            if terms:
                text += "<br>" + "<br>".join(terms)
        module_notes.append({"module":str(module), "count":int(module_counts.get(module, 0)), "display_count":int((display["module"].astype(str)==module).sum()), "center":center, "terms":terms})
        heat.add_annotation(name=f"BRA_MODULE_NOTE::{module}", xref="x2", yref="y2", x=.03, y=center,
            text=f"<b>{module}</b><br>{int(module_counts.get(module,0))} genes<br>"+"<br>".join(_wrap_full_plot_label(term,28) for term in terms),
            showarrow=False,xanchor="left",yanchor="middle",align="left")
    for boundary in boundaries[:-1]:
        heat.add_hline(y=boundary, line_width=1, line_color="#d0d7d2", row=1, col=1)
    heat.update_yaxes(tickmode="array", tickvals=list(centers.values()), ticktext=list(centers.keys()), autorange="reversed", title_text="Gene modules", showgrid=False, zeroline=False, row=1, col=1)
    heat.update_yaxes(range=[len(display) - 0.5, -0.5], showticklabels=False, showgrid=False, zeroline=False, row=1, col=2)
    heat.update_xaxes(title_text="Samples", tickangle=-60, showgrid=False, zeroline=False, row=1, col=1)
    heat.update_xaxes(visible=False, range=[0, 1], showgrid=False, zeroline=False, row=1, col=2)
    heat.update_layout(title={"text": "Module expression heatmap with functional enrichment", "x": 0.5}, meta={"bra_kind":"module_expression_heatmap","bra_module_notes":module_notes,"bra_module_display_rows":len(display),"bra_module_axes": [{"axis": "yaxis", "values": list(centers.keys()), "tickvals": list(centers.values())}]}, height=min(1700, max(720, 430 + 45 * len(centers))), showlegend=False, margin={"l": 75, "r": 100, "t": 58, "b": 105})
    if group_col and not metadata.empty:
        ordered_meta = metadata.set_index(sample_id_col)
        groups: list[tuple[str, int, int]] = []
        start = 0
        current = None
        for i, sample in enumerate(ordered_samples):
            value_obj: object = ""
            if sample in ordered_meta.index:
                value_obj = ordered_meta.loc[sample, group_col]
                if isinstance(value_obj, pd.Series):
                    value_obj = value_obj.iloc[0]
            value = str(value_obj)
            if current is None:
                current, start = value, i
            elif value != current:
                groups.append((current, start, i - 1)); current, start = value, i
        if current is not None:
            groups.append((current, start, len(ordered_samples) - 1))
        for label, lo, hi in groups:
            heat.add_annotation(x=ordered_samples[(lo + hi) // 2], y=1.06, xref="x", yref="paper", text=label, showarrow=False, font={"size": 12})
    write_plot(heat, output_dir / "module_expression_heatmap_interactive.html")

    # Per-module trend panels across the ordered samples, analogous to vendor trend plots.
    trend_modules = list(module_counts.loc[module_order].sort_values(ascending=False).head(12).index)
    trend_fig = make_subplots(rows=len(trend_modules), cols=1, shared_xaxes=True, vertical_spacing=min(0.03, 0.16 / max(1, len(trend_modules))), subplot_titles=[f"{module} · Gene size: {int(module_counts[module])}" for module in trend_modules])
    for row_index, module in enumerate(trend_modules, start=1):
        block = trends.loc[trends["module"].astype(str).eq(module)].set_index("sample_id").reindex(ordered_samples)
        trend_fig.add_trace(go.Scatter(x=ordered_samples, y=block["mean_zscore"], mode="lines+markers", line={"width": 2}, marker={"size": 5}, name=module, showlegend=False, customdata=block[["gene_count"]].to_numpy(), hovertemplate="Sample %{x}<br>Mean Z %{y:.3f}<br>Genes %{customdata[0]}<extra></extra>", meta={"bra_module_raw": str(module)}), row=row_index, col=1)
        trend_fig.update_yaxes(title_text="Mean Z", showgrid=False, zeroline=True, zerolinecolor="#aeb8b1", zerolinewidth=1.1, row=row_index, col=1)
        trend_fig.update_xaxes(showgrid=False, zeroline=False, row=row_index, col=1)
    trend_fig.update_xaxes(title_text="Samples", tickangle=-60, showgrid=False, row=len(trend_modules), col=1)
    for annotation, module in zip(trend_fig.layout.annotations, trend_modules):
        annotation.name = f"BRA_MODULE::{module}"
    trend_fig.update_layout(title={"text": "Module expression trends", "x": 0.5}, height=max(620, 150 * len(trend_modules)))
    write_plot(trend_fig, output_dir / "module_expression_trends_interactive.html")
    return ["module_expression_heatmap_interactive.html", "module_expression_trends_interactive.html"]


GO_ROOTS = {"BP": "GO:0008150", "MF": "GO:0003674", "CC": "GO:0005575"}
GO_BRANCH_NAMES = {"BP": "Biological Process", "MF": "Molecular Function", "CC": "Cellular Component"}
GO_BRANCH_COLORS = {"BP": "#f8766d", "MF": "#619cff", "CC": "#00ba38"}


_GO_SUPPORT_CACHE = OrderedDict()


def _go_support_tables(output_dir: Path) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    node_path = output_dir / "go_ontology_nodes.tsv"
    edge_path = output_dir / "go_ontology_edges.tsv"
    mapping_path = output_dir / "annotation_mapping_used.tsv"
    if not node_path.is_file() or not edge_path.is_file() or not mapping_path.is_file():
        return pd.DataFrame(), pd.DataFrame(), pd.DataFrame()
    paths = (node_path, edge_path, mapping_path, output_dir / "gene_universe_used.tsv")
    key = tuple((str(path.resolve()), path.stat().st_mtime_ns, path.stat().st_ctime_ns, path.stat().st_ino, path.stat().st_size) if path.is_file() else (str(path.resolve()), None, None) for path in paths)
    if key in _GO_SUPPORT_CACHE:
        _GO_SUPPORT_CACHE.move_to_end(key)
        return tuple(frame.copy(deep=True) for frame in _GO_SUPPORT_CACHE[key])
    nodes = read_table(str(node_path))
    edges = read_table(str(edge_path))
    mapping = read_table(str(mapping_path), dtype={"gene_id": "string", "term_id": "string"})
    if "GO_ID" not in nodes.columns or not {"parent_id", "child_id"}.issubset(edges.columns):
        return pd.DataFrame(), pd.DataFrame(), pd.DataFrame()
    nodes["GO_ID"] = nodes["GO_ID"].astype(str)
    nodes["term"] = nodes.get("term", nodes["GO_ID"]).fillna(nodes["GO_ID"]).astype(str)
    nodes["ontology"] = nodes.get("ontology", pd.Series("", index=nodes.index)).fillna("").astype(str).str.upper()
    edges["parent_id"] = edges["parent_id"].astype(str)
    edges["child_id"] = edges["child_id"].astype(str)
    if "ontology" in edges.columns:
        edges["ontology"] = edges["ontology"].fillna("").astype(str).str.upper()
    mapping["gene_id"] = mapping["gene_id"].astype(str)
    mapping["term_id"] = mapping["term_id"].astype(str)
    universe_path = output_dir / "gene_universe_used.tsv"
    if universe_path.is_file():
        try:
            universe = read_table(str(universe_path), dtype="string")
            universe_genes = set(universe.iloc[:, 0].dropna().astype(str))
            mapping = mapping.loc[mapping["gene_id"].isin(universe_genes)].copy()
        except Exception as exc:
            print(f"WARNING: Cannot read the saved gene universe {universe_path}: {exc}. Universe-dependent GO supplemental plots were skipped.", file=sys.stderr)
            return pd.DataFrame(), pd.DataFrame(), pd.DataFrame()
    _GO_SUPPORT_CACHE[key] = (nodes, edges, mapping)
    while len(_GO_SUPPORT_CACHE) > 2:
        _GO_SUPPORT_CACHE.popitem(last=False)
    return tuple(frame.copy(deep=True) for frame in (nodes, edges, mapping))


def _go_graphs(nodes: pd.DataFrame, edges: pd.DataFrame) -> dict[str, nx.DiGraph]:
    graphs: dict[str, nx.DiGraph] = {}
    node_branch = dict(zip(nodes["GO_ID"].astype(str), nodes["ontology"].astype(str))) if not nodes.empty else {}
    edge_records = edges.to_dict('records')
    for branch in ("BP", "MF", "CC"):
        graph = nx.DiGraph()
        branch_nodes = nodes.loc[nodes["ontology"].eq(branch), "GO_ID"].astype(str).tolist() if not nodes.empty else []
        graph.add_nodes_from(branch_nodes)
        for row in edge_records:
            parent = str(row.get("parent_id", ""))
            child = str(row.get("child_id", ""))
            edge_branch = str(row.get("ontology", "") or node_branch.get(child, "")).upper()
            if edge_branch == branch and parent and child:
                graph.add_edge(parent, child, relationship=str(row.get("relationship", "parent")))
        root = GO_ROOTS[branch]
        if root in node_branch or graph.number_of_nodes():
            graph.add_node(root)
        graphs[branch] = graph
    return graphs


def _go_levels(graph: nx.DiGraph, root: str) -> dict[str, int]:
    if graph.number_of_nodes() == 0:
        return {}
    levels: dict[str, int] = {}
    try:
        order = list(nx.topological_sort(graph))
    except nx.NetworkXUnfeasible:
        order = list(graph.nodes())
    for node in order:
        preds = [p for p in graph.predecessors(node) if p in levels]
        if node == root:
            levels[node] = 0
        elif preds:
            levels[node] = max(levels[p] + 1 for p in preds)
        else:
            levels[node] = 0
    if root in graph:
        try:
            reachable = nx.descendants(graph, root) | {root}
            # A subgraph exported from GO.db should be rooted. Keep unreachable obsolete
            # terms, if any, at their local level rather than failing the plot.
            for node in reachable:
                if node not in levels:
                    levels[node] = 0
        except Exception:
            pass
    return levels


def _go_ancestor_sets(graph: nx.DiGraph, terms: Iterable[str]) -> dict[str, set[str]]:
    result: dict[str, set[str]] = {}
    for term in terms:
        term = str(term)
        if term in graph:
            result[term] = set(nx.ancestors(graph, term)) | {term}
        else:
            result[term] = {term}
    return result


def _discover_gene_lengths(config: dict) -> pd.DataFrame:
    """Recover bacterial gene lengths from the RNA-processing handoff.

    RNA Processing already exports ``gene_lengths.tsv`` and ``features.saf``.
    Prefer those exact sources, then fall back to coordinate tables or a GFF/GTF
    referenced by downstream configuration.  This avoids reporting gene length as
    unavailable simply because the GO result folder is a sibling of RNA Processing.
    """
    result_raw = str(config.get("result_file", "") or "").strip().strip('"')
    result_path = Path(result_raw) if result_raw else None
    if result_path is not None and result_path.is_file():
        try:
            source = read_table(str(result_path), dtype=dict.fromkeys(("gene_id", "GeneID", "Geneid", "locus_tag", "gene", "ID", "name"), "string"))
            from visualization_studio import _merge_genome_coordinates
            recovered = _merge_genome_coordinates(source, result_path)
            gene_col = first_existing(recovered, ["gene_id", "GeneID", "Geneid", "locus_tag", "gene", "ID", "name"])
            start_col = first_existing(recovered, ["start", "Start", "gene_start", "chromStart"])
            end_col = first_existing(recovered, ["end", "End", "gene_end", "chromEnd"])
            if gene_col and start_col and end_col:
                out = pd.DataFrame({
                    "gene_id": recovered[gene_col].astype(str).str.strip(),
                    "length_bp": pd.to_numeric(recovered[end_col], errors="coerce")
                    - pd.to_numeric(recovered[start_col], errors="coerce") + 1,
                })
                out = out.loc[out["gene_id"].ne("") & out["length_bp"].gt(0)].copy()
                if not out.empty:
                    out["length_bp"] = out["length_bp"].round().astype(int)
                    return out.drop_duplicates("gene_id", keep="first")
        except Exception:
            pass

    candidates: list[Path] = []
    seen: set[str] = set()

    def add(raw: object) -> None:
        value = str(raw or "").strip().strip('"')
        if not value:
            return
        path = Path(value)
        if path.exists():
            key = str(path.resolve())
            if key not in seen:
                seen.add(key); candidates.append(path.resolve())

    for key in ("gene_length_file", "gene_lengths_file", "coordinate_file", "gene_metadata_file", "annotation_file", "gene_annotation_file"):
        add(config.get(key))
    reference = config.get("reference")
    if isinstance(reference, dict):
        add(reference.get("annotation"))
    staged = config.get("staged_annotation_reference")
    if staged:
        staged_root = Path(staged).resolve()
        for name in ("gene_lengths.tsv", "features.saf", "annotation normalized.gff3", "annotation.normalized.gff3"):
            candidate = staged_root / name
            if candidate.is_file() and candidate.resolve().parent == staged_root:
                add(candidate)

    seeds = []
    if result_path is not None:
        seeds.append(result_path.parent)
    for key in ("mapping_file", "annotation_table_file", "annotation_sequence_file"):
        raw = str(config.get(key, "") or "").strip()
        if raw:
            path = Path(raw)
            seeds.append(path if path.is_dir() else path.parent)

    relatives = (
        "gene_lengths.tsv", "gene lengths.tsv",
        "reference/gene_lengths.tsv", "Reference support/gene_lengths.tsv",
        "analysis_ready/reference/gene_lengths.tsv", "Intermediate files/Reference/gene_lengths.tsv",
        "features.saf", "reference/features.saf", "Reference support/features.saf",
        "analysis_ready/reference/features.saf", "Intermediate files/Reference/features.saf",
        "gene_coordinates.tsv", "gene coordinates.tsv", "Reference support/gene coordinates.tsv",
        "Reference support/gene_coordinates.tsv", "reference/gene_coordinates.tsv",
        "annotation.normalized.gff3", "reference/annotation.normalized.gff3",
        "analysis_ready/reference/annotation.normalized.gff3",
    )
    for seed in seeds:
        current = seed
        for _ in range(6):
            for rel in relatives:
                add(current / rel)
            if current.parent == current:
                break
            current = current.parent

    for candidate in candidates:
        if not candidate.is_file():
            continue
        lower = candidate.name.lower()
        try:
            if lower.endswith((".gff", ".gff3", ".gtf")):
                frame = pd.read_csv(candidate, sep="\t", comment="#", header=None, usecols=[2,3,4,8], names=["feature_type","start","end","attributes"], dtype={"attributes":str})
                frame = frame.loc[frame["feature_type"].astype(str).str.casefold().isin({"gene","cds"})].copy()
                if frame.empty:
                    continue
                def attr_id(raw: object) -> str:
                    value=str(raw or "")
                    for key in ("locus_tag", "gene_id", "ID", "gene", "Name", "Parent"):
                        m=re.search(rf'(?:^|;)\s*{re.escape(key)}[=\s]+[\"\']?([^;\"\']+)', value)
                        if m:
                            return re.sub(r'^(gene|cds|rna)-', '', m.group(1).strip(), flags=re.I)
                    return ""
                out=pd.DataFrame({"gene_id":frame["attributes"].map(attr_id),"length_bp":pd.to_numeric(frame["end"],errors="coerce")-pd.to_numeric(frame["start"],errors="coerce")+1})
            else:
                frame = read_table(str(candidate), dtype=dict.fromkeys(("GeneID", "gene_id", "gene", "ID", "locus_tag", "original_id"), "string"))
                gene_col = first_existing(frame, ["GeneID", "gene_id", "gene", "ID", "locus_tag", "original_id"])
                length_col = first_existing(frame, ["length_bp", "Length", "length", "gene_length", "geneLength"])
                if gene_col and length_col:
                    out = pd.DataFrame({"gene_id": frame[gene_col].astype(str).str.strip(), "length_bp": pd.to_numeric(frame[length_col], errors="coerce")})
                else:
                    start_col = first_existing(frame, ["Start", "start", "gene_start", "chromStart"])
                    end_col = first_existing(frame, ["End", "end", "gene_end", "chromEnd"])
                    if not gene_col or not start_col or not end_col:
                        continue
                    out = pd.DataFrame({"gene_id": frame[gene_col].astype(str).str.strip(), "length_bp": pd.to_numeric(frame[end_col], errors="coerce") - pd.to_numeric(frame[start_col], errors="coerce") + 1})
        except Exception:
            continue
        out = out.loc[out["gene_id"].ne("") & pd.to_numeric(out["length_bp"], errors="coerce").gt(0)].copy()
        if not out.empty:
            out["length_bp"] = pd.to_numeric(out["length_bp"], errors="coerce").round().astype(int)
            return out.drop_duplicates("gene_id", keep="first")
    return pd.DataFrame(columns=["gene_id", "length_bp"])


def _enrichment_term_catalog(config: dict, frame: pd.DataFrame) -> tuple[list[dict], float]:
    """Build a compact catalog for local filtering/redrawing of tested terms."""
    cutoff = float(config.get("term_padj_cutoff", config.get("padj_cutoff", .05)) or .05)
    id_col = first_existing(frame, ["ID", "term_id", "pathway_id", "pathway"])
    label_col = first_existing(frame, ["Description", "term_name", "pathway_name", "pathway"]) or id_col
    padj_col = first_existing(frame, ["p.adjust", "p_adjust_BH", "padj", "FDR", "qvalue"])
    p_col = first_existing(frame, ["pvalue", "PValue", "p.value"])
    count_col = first_existing(frame, ["SignificantGenes", "Count", "setSize", "size"])
    set_size_col = first_existing(frame, ["GeneSetSize", "Annotated", "setSize", "size"])
    rich_col = first_existing(frame, ["RichFactor", "rich_factor", "GeneRatioNumeric"])
    category_col = first_existing(frame, ["ontology", "Category", "category", "source"])
    nes_col = first_existing(frame, ["NES", "enrichmentScore"])
    up_col = first_existing(frame, ["UpregulatedGenes", "up_count", "Up"])
    down_col = first_existing(frame, ["DownregulatedGenes", "down_count", "Down"])
    if not id_col or not label_col:
        return [], cutoff

    def number(value: object) -> float | None:
        parsed = pd.to_numeric(value, errors="coerce") if np.isscalar(value) or value is None else pd.to_numeric(pd.Series([value]), errors="coerce").iloc[0]
        return float(parsed) if pd.notna(parsed) and math.isfinite(float(parsed)) else None

    catalog: list[dict] = []
    seen: set[str] = set()
    for _, row in frame.iterrows():
        term_id = str(row.get(id_col, "") or "").strip()
        if not term_id or term_id in seen:
            continue
        seen.add(term_id)
        padj = number(row.get(padj_col)) if padj_col else None
        pvalue = number(row.get(p_col)) if p_col else None
        count = number(row.get(count_col)) if count_col else 1.0
        rich = number(row.get(rich_col)) if rich_col else None
        if rich is None and count_col and set_size_col:
            denominator = number(row.get(set_size_col))
            if count is not None and denominator not in (None, 0):
                rich = count / denominator
        raw_category = str(row.get(category_col, "Other") or "Other").strip() if category_col else "Other"
        ontology_code = raw_category.upper()
        status = "Not available" if padj is None else ("Significant" if padj <= cutoff else "Not significant")
        catalog.append({
            "id": term_id,
            "label": str(row.get(label_col, term_id) or term_id).strip() or term_id,
            "pvalue": pvalue,
            "padj": padj,
            "significance": status,
            "score": (-math.log10(max(padj, np.finfo(float).tiny)) if padj is not None else None),
            "count": count if count is not None else 1.0,
            "rich_factor": rich,
            "upregulated_count": number(row.get(up_col)) if up_col else 0.0,
            "downregulated_count": number(row.get(down_col)) if down_col else 0.0,
            "ontology": ontology_code if ontology_code in GO_BRANCH_NAMES else (raw_category or "Other"),
            "category": GO_BRANCH_NAMES.get(ontology_code, raw_category or "Other"),
            "colour": GO_BRANCH_COLORS.get(ontology_code, "#87968d"),
            "nes": number(row.get(nes_col)) if nes_col else None,
        })
    return catalog, cutoff


def _enrichment_plot_meta(kind: str, catalog: list[dict], cutoff: float,
                          automatic_ids: Iterable[object], limit: int,
                          **extra: object) -> dict:
    automatic = [str(value) for value in automatic_ids]
    return {
        "bra_kind": kind,
        "bra_visible_terms": automatic,
        "bra_auto_term_ids": automatic,
        "bra_enrichment_term_catalog": catalog,
        "bra_significance_cutoff": cutoff,
        "bra_manual_term_limit": limit,
        **extra,
    }


def _enrichment_richfactor_and_circos(config: dict, result: pd.DataFrame, output_dir: Path) -> list[str]:
    """Create linked RichFactor and enrichment Circos summaries for GO/KEGG/etc."""
    created: list[str] = []
    if result.empty:
        return created
    id_col = first_existing(result, ["ID", "term_id", "pathway_id", "pathway"])
    desc_col = first_existing(result, ["Description", "term_name", "pathway_name", "pathway"]) or id_col
    padj_col = first_existing(result, ["p.adjust", "p_adjust_BH", "padj", "FDR", "qvalue"])
    p_col = first_existing(result, ["pvalue", "PValue", "p.value"]) or padj_col
    rich_col = first_existing(result, ["RichFactor", "rich_factor", "GeneRatioNumeric"])
    count_col = first_existing(result, ["SignificantGenes", "Count", "setSize", "size"])
    size_col = first_existing(result, ["GeneSetSize", "Annotated", "setSize", "size"])
    genes_col = first_existing(result, ["geneID", "leadingEdge", "leading_edge", "core_enrichment"])
    if not id_col or not desc_col or not padj_col:
        return created
    frame = result.copy()
    frame[padj_col] = pd.to_numeric(frame[padj_col], errors="coerce")
    if p_col:
        frame[p_col] = pd.to_numeric(frame[p_col], errors="coerce")
    if rich_col:
        frame[rich_col] = pd.to_numeric(frame[rich_col], errors="coerce")
    elif count_col and size_col:
        num = pd.to_numeric(frame[count_col], errors="coerce")
        den = pd.to_numeric(frame[size_col], errors="coerce")
        frame["RichFactor"] = num / den.replace(0, np.nan)
        rich_col = "RichFactor"
    if not rich_col:
        return created
    frame["label"] = frame[desc_col].fillna(frame[id_col]).astype(str)
    frame["minus_log10_adjusted_p"] = safe_neg_log10(frame[padj_col])
    frame["plot_count"] = pd.to_numeric(frame[count_col], errors="coerce").fillna(1) if count_col else 1
    category_col = first_existing(frame, ["ontology", "Category", "category", "source"])
    frame["plot_category"] = frame[category_col].fillna("Other").astype(str) if category_col else str(config.get("annotation_source", "Enrichment"))
    frame["plot_category"] = frame["plot_category"].map(lambda value: GO_BRANCH_NAMES.get(str(value).strip().upper(), str(value)))
    frame["__bra_term"] = frame[id_col].astype(str)
    frame["__bra_label"] = frame["label"].astype(str)
    frame["__bra_genes"] = frame[genes_col].fillna("").astype(str) if genes_col else ""
    term_catalog, significance_cutoff = _enrichment_term_catalog(config, frame)
    catalog_by_id = {item["id"]: item for item in term_catalog}
    frame["__bra_pvalue"] = frame["__bra_term"].map(lambda value: catalog_by_id.get(value, {}).get("pvalue"))
    frame["__bra_significance"] = frame["__bra_term"].map(lambda value: catalog_by_id.get(value, {}).get("significance", "Not available"))
    # More than about thirty named biological categories cannot be read in one
    # fixed-height panel.  Keep the strongest terms and grow the canvas by row.
    top_n = max(6, min(14, int(config.get("top_terms", 30))))
    top = frame.sort_values([padj_col, "minus_log10_adjusted_p"], ascending=[True, False], na_position="last").head(top_n).copy()
    if top.empty:
        return created
    rich_table = top[[id_col, desc_col, padj_col, rich_col, "plot_count", "plot_category"]].copy()
    rich_table.columns = ["term_id", "term_name", "adjusted_p", "rich_factor", "gene_count", "category"]
    if p_col and p_col != padj_col:
        rich_table["nominal_p"] = pd.to_numeric(top[p_col], errors="coerce").to_numpy()
    rich_table.to_csv(output_dir / "enrichment_rich_factor.tsv", sep="\t", index=False)

    # Keep ontology/source groups together (BP, CC, MF, KEGG, ...), following
    # the grouped-category convention used in bacterial functional summaries.
    ordered = top.sort_values(["plot_category", rich_col], kind="stable").copy()
    bubble = px.scatter(
        ordered, x=rich_col, y="label", size="plot_count",
        color="minus_log10_adjusted_p",
        custom_data=["__bra_term", "__bra_label", "__bra_genes", "plot_count", padj_col, "__bra_pvalue", "__bra_significance"],
        labels={rich_col: "Rich factor", "label": "Term", "minus_log10_adjusted_p": "−log₁₀ adjusted p"},
        color_continuous_scale="Viridis",
    )
    bubble.for_each_trace(lambda tr: tr.update(customdata=[["BRA_SELECTION", *row] for row in tr.customdata] if tr.customdata is not None else tr.customdata, hovertemplate="<b>%{customdata[2]}</b><br>Term ID %{customdata[1]}<br>Rich factor %{x:.3f}<br>p-value %{customdata[6]:.3g}<br>Adjusted p %{customdata[5]:.3g}<br>Significance %{customdata[7]}<br>Genes %{customdata[4]}<br><extra></extra>", meta={"bra_role":"enrichment_dot"}))
    tickvals = ordered["label"].astype(str).tolist()
    bubble.update_yaxes(
        tickmode="array",
        tickvals=tickvals,
        ticktext=[_wrap_full_plot_label(v, 36) for v in tickvals],
        categoryorder="array",
        categoryarray=tickvals,
        automargin=True,
        domain=[0, 1], title_text="",
    )
    bubble.update_xaxes(title_text="Rich factor", title_standoff=12, automargin=True, showticklabels=True, domain=[0.0, DOT_PLOT_DOMAIN_RIGHT])
    bubble.update_layout(
        title={"text":""},
        meta=_enrichment_plot_meta(
            "enrichment_rich_factor", term_catalog, significance_cutoff,
            ordered[id_col].astype(str).tolist(), 24,
        ),
        height=max(680, 41 * len(ordered) + 145),
        # The size key and p-value gradient occupy the reserved paper-domain
        # lane to the right of DOT_PLOT_DOMAIN_RIGHT.  A large right margin
        # shrinks that paper domain and pulls both legends back over the data.
        margin={"l":255,"r":8,"t":28,"b":64},
        coloraxis_colorbar={"title":{"text":"−log₁₀ adjusted p","side":"right"},"x":DOT_COLORBAR_X,"xanchor":"center","y":.46,"yanchor":"middle","len":.48,"thickness":18},
    )
    _add_dot_size_legend(bubble, ordered["plot_count"], "Number of genes")
    write_plot(bubble, output_dir / "enrichment_rich_factor_interactive.html")
    created.append("enrichment_rich_factor_interactive.html")

    # Keep the default perimeter readable at ordinary embedded-report widths.
    # Callers may explicitly raise this to twenty; complete names remain in
    # hover and click payloads rather than competing for perimeter space.
    circos_top_n = max(15, min(20, int(config.get("circos_top_terms", 15))))
    circ = frame.sort_values(["plot_category", padj_col], kind="stable").head(circos_top_n).copy().reset_index(drop=True)
    n = len(circ)
    gap_angle, usable_arc, arc_start = 0.0, 360.0, -90.0
    theta = arc_start + (np.arange(n) + .5) * usable_arc / max(1, n)
    width = usable_arc / max(1, n) * .92
    rich = pd.to_numeric(circ[rich_col], errors="coerce").fillna(0).clip(lower=0)
    rich_scale = rich / max(float(rich.max()), 1e-12)
    counts = pd.to_numeric(circ["plot_count"], errors="coerce").fillna(0).clip(lower=0)
    count_scale = counts / max(float(counts.max()), 1.0)
    up_col = first_existing(circ, ["UpregulatedGenes", "up_count", "Up"])
    down_col = first_existing(circ, ["DownregulatedGenes", "down_count", "Down"])
    up = pd.to_numeric(circ[up_col], errors="coerce").fillna(0) if up_col else pd.Series(0, index=circ.index)
    down = pd.to_numeric(circ[down_col], errors="coerce").fillna(0) if down_col else pd.Series(0, index=circ.index)
    count_cap = max(float(max(up.max(), down.max())), 1.0)
    sig = safe_neg_log10(circ[padj_col])
    label_terms = circ[id_col].astype(str).tolist()
    category_code = {value: key for key, value in GO_BRANCH_NAMES.items()}
    category_colors = [GO_BRANCH_COLORS.get(category_code.get(str(value), str(value).strip().upper()), "#87968d") for value in circ["plot_category"]]
    custom = [["BRA_SELECTION", str(row[id_col]), str(row["label"]), str(row.get("__bra_genes", "")), float(row[padj_col]) if pd.notna(row[padj_col]) else None, float(rich.iloc[i]), float(up.iloc[i]), float(down.iloc[i]), float(counts.iloc[i]), str(row["plot_category"]), row.get("__bra_pvalue"), str(row.get("__bra_significance", "Not available"))] for i, (_, row) in enumerate(circ.iterrows())]
    polar = go.Figure()
    common_marker = {"line": {"color": "rgba(255,255,255,.88)", "width": .7}}
    common_hover = "<br>p-value %{customdata[10]:.3g}<br>Adjusted p %{customdata[4]:.3g}<br>Significance %{customdata[11]}"
    polar.add_trace(go.Barpolar(theta=theta, r=.10 + .34 * rich_scale, base=.18, width=width, marker={"color":"#6f4b8b", **common_marker}, customdata=custom, hovertemplate="<b>%{customdata[2]}</b><br>Rich factor %{customdata[5]:.3f}" + common_hover + "<extra>Click to show members</extra>", name="Rich factor", meta={"bra_role":"rich_factor_track"}))
    polar.add_trace(go.Barpolar(theta=theta, r=.08 + .30 * (down / count_cap), base=.62, width=width, marker={"color":"#2f86d3", **common_marker}, customdata=custom, hovertemplate="<b>%{customdata[2]}</b><br>Down-regulated genes %{customdata[7]}" + common_hover + "<extra>Click to show members</extra>", name="Down-regulated", meta={"bra_role":"down_track"}))
    polar.add_trace(go.Barpolar(theta=theta, r=.08 + .30 * (up / count_cap), base=1.02, width=width, marker={"color":"#d95f52", **common_marker}, customdata=custom, hovertemplate="<b>%{customdata[2]}</b><br>Up-regulated genes %{customdata[6]}" + common_hover + "<extra>Click to show members</extra>", name="Up-regulated", meta={"bra_role":"up_track"}))
    polar.add_trace(go.Barpolar(theta=theta, r=np.full(n, .27), base=1.42, width=width, marker={"color":sig, "colorscale":"Viridis", "showscale":True, "colorbar":{"title":{"text":"−log₁₀ adjusted p","side":"right"},"x":1.055,"xanchor":"left","y":.50,"yanchor":"middle","len":.42,"thickness":16}, **common_marker}, customdata=custom, hovertemplate="<b>%{customdata[2]}</b>" + common_hover + "<extra>Click to show members</extra>", name="Significance", showlegend=False, meta={"bra_role":"significance_track"}))
    polar.add_trace(go.Barpolar(theta=theta, r=.10 + .40 * count_scale, base=1.79, width=width, marker={"color":"#d6a33d", **common_marker}, customdata=custom, hovertemplate="<b>%{customdata[2]}</b><br>Number of genes %{customdata[8]:.0f}" + common_hover + "<extra>Click to show members</extra>", name="Gene count", meta={"bra_role":"count_track"}))
    ontology_categories = circ["plot_category"].astype(str).tolist()
    polar.add_trace(go.Barpolar(theta=theta, r=np.full(n, .22), base=2.39, width=width, marker={"color":category_colors, **common_marker}, customdata=custom, hovertemplate="<b>%{customdata[2]}</b><br>%{customdata[9]}" + common_hover + "<extra>Click to show members</extra>", name="Ontology", showlegend=False, meta={"bra_role":"ontology_track", "bra_ontology_categories":ontology_categories}))
    for category in dict.fromkeys(circ["plot_category"].astype(str)):
        code = category_code.get(category, category.strip().upper())
        polar.add_trace(go.Scatterpolar(
            theta=[None], r=[None], mode="markers",
            marker={"size": 10, "color": GO_BRANCH_COLORS.get(code, "#87968d")},
            name=category, hoverinfo="skip", showlegend=True,
            meta={"bra_role": "legend_only", "bra_ontology_category": category},
        ))
    key_category_colors = list(dict(zip(ontology_categories, category_colors)).values())
    layers = [
        ("Ontology / category", 2.46, .22, key_category_colors),
        ("Gene count", 1.85, .50, ["#d6a33d"]),
        ("Enrichment significance · Viridis", 1.495, .27, ["#440154", "#482878", "#3e4989", "#31688e", "#26828e", "#1f9e89", "#35b779", "#6ece58", "#b5de2b", "#fde725"]),
        ("Differential expression · up", .97, .38, ["#d95f52"]),
        ("Differential expression · down", .50, .38, ["#2f86d3"]),
        ("Rich factor", 0, .44, ["#6f4b8b"]),
    ]
    key_annotations = []
    for index, (name, base, thickness, colors) in enumerate(layers):
        polar.add_trace(go.Barpolar(subplot="polar2", theta=[90+(i+.5)*180/len(colors) for i in range(len(colors))], r=[thickness]*len(colors), base=base, width=180/len(colors),
            marker={"color": colors, "line": {"width": 0}}, name=name, hoverinfo="skip",
            opacity=0, showlegend=False, meta={"bra_role": "circos_layer_key"}))
        key_annotations.append({"name": f"BRA_CIRCOS_KEY_{index}", "text": name, "xref": "paper", "yref": "paper",
            "x": .39, "y": .97-.020*index, "showarrow": False, "captureevents": False,
            "xanchor": "left", "yanchor": "middle", "font": {"size": 10, "color": "#34483c"}})
    circos_members = dict(zip(frame["__bra_term"], frame["__bra_genes"]))
    circos_catalog = [{**item, "genes": circos_members.get(item["id"], "")} for item in term_catalog]
    polar.update_layout(title={"text": ""}, meta=_enrichment_plot_meta("enrichment_circos", circos_catalog,
        significance_cutoff, label_terms, 20, bra_track_order=["ontology", "gene_count", "significance", "upregulated", "downregulated", "rich_factor"],
        bra_circos_label_terms=label_terms, bra_circos_gap_angle=gap_angle, bra_circos_arc_start=arc_start,
        bra_circos_usable_arc=usable_arc, bra_circos_layer_key=True),
        polar={"domain": {"x": [.07, .93], "y": [.10, .73]}, "radialaxis": {"visible": False, "range": [0, 2.7], "showgrid": False},
            "angularaxis": {"visible": False, "direction": "clockwise", "rotation": 0, "showgrid": False}},
        polar2={"domain": {"x": [.02, .20], "y": [.74, 1]}, "sector": [90, 270],
            "radialaxis": {"visible": False, "range": [0, 2.7], "showgrid": False},
            "angularaxis": {"visible": False, "direction": "counterclockwise", "rotation": 0, "showgrid": False}},
        xaxis={"visible": False, "domain": [0, 1], "range": [0, 1], "fixedrange": True},
        yaxis={"visible": False, "domain": [0, 1], "range": [0, 1], "fixedrange": True}, dragmode=False,
        annotations=key_annotations, shapes=[], showlegend=False,
        height=820, margin={"l": 42, "r": 145, "t": 22, "b": 40})
    polar.update_traces(showlegend=False)
    circ_table = pd.DataFrame({"term_id": circ[id_col], "term_name": circ["label"], "adjusted_p": pd.to_numeric(circ[padj_col], errors="coerce"), "minus_log10_adjusted_p": sig, "gene_count": counts, "rich_factor": rich, "upregulated_genes": up, "downregulated_genes": down, "category": circ["plot_category"]})
    circ_table.to_csv(output_dir / "enrichment_circos_summary.tsv", sep="\t", index=False)
    write_plot(polar, output_dir / "enrichment_circos_interactive.html")
    created.append("enrichment_circos_interactive.html")
    return created


def _enrichment_gene_term_chord(config: dict, result: pd.DataFrame, output_dir: Path) -> list[str]:
    """Create a bounded circular gene–term relationship view from existing results."""
    cutoff = float(config.get("term_padj_cutoff", config.get("padj_cutoff", .05)) or .05)

    def normalized_terms(frame: pd.DataFrame, source: str) -> list[dict]:
        if frame is None or frame.empty:
            return []
        id_col = first_existing(frame, ["ID", "term_id", "pathway_id", "pathway"])
        name_col = first_existing(frame, ["Description", "term_name", "pathway_name", "pathway"]) or id_col
        padj_col = first_existing(frame, ["p.adjust", "p_adjust_BH", "padj", "FDR", "qvalue"])
        genes_col = first_existing(frame, ["geneID", "genes", "leadingEdge", "leading_edge", "core_enrichment"])
        if not id_col or not name_col or not padj_col or not genes_col:
            return []
        adjusted = pd.to_numeric(frame[padj_col], errors="coerce")
        rows: list[dict] = []
        for index, row in frame.iterrows():
            genes = list(dict.fromkeys(_split_gene_values(row.get(genes_col))))
            term_id = str(row.get(id_col, "") or "").strip()
            if not term_id or not genes:
                continue
            term_name = str(row.get(name_col, "") or term_id).strip() or term_id
            rows.append({
                "term_id": term_id, "term_name": term_name, "source": source,
                "adjusted_p": (float(adjusted.loc[index]) if pd.notna(adjusted.loc[index]) else None), "genes": genes,
            })
        return rows

    catalog_frames: list[tuple[pd.DataFrame, str]] = [(result, "GO enrichment")]
    term_rows = normalized_terms(result, "GO enrichment")
    pathway_path = output_dir / "pathway_enrichment_results.tsv"
    if pathway_path.is_file():
        try:
            pathway_result = read_table(str(pathway_path))
            catalog_frames.append((pathway_result, "Pathway enrichment"))
            term_rows.extend(normalized_terms(pathway_result, "Pathway enrichment"))
        except Exception as exc:
            print(f"WARNING: Optional pathway enrichment could not be added to the gene-term chord view. {exc}", file=sys.stderr)
    if not term_rows:
        return []
    unique_terms: dict[tuple[str, str], dict] = {}
    for row in term_rows:
        key = (row["source"], row["term_id"])
        previous = unique_terms.get(key)
        row_padj = row["adjusted_p"] if row["adjusted_p"] is not None else math.inf
        previous_padj = previous["adjusted_p"] if previous and previous["adjusted_p"] is not None else math.inf
        if previous is None or row_padj < previous_padj:
            unique_terms[key] = row
    ranked_terms = sorted(
        (row for row in unique_terms.values() if row["adjusted_p"] is not None and row["adjusted_p"] <= cutoff),
        key=lambda row: (row["adjusted_p"], row["term_name"].casefold(), row["term_id"]),
    )
    term_cap = max(6, min(16, int(config.get("gene_term_chord_top_terms", 14) or 14)))
    selected_terms = ranked_terms[:term_cap]

    chord_catalog: list[dict] = []
    catalog_ids: set[str] = set()
    genes_by_id: dict[str, list[str]] = {}
    source_by_id: dict[str, str] = {}
    for frame, source in catalog_frames:
        frame_terms = normalized_terms(frame, source)
        for row in frame_terms:
            genes_by_id.setdefault(row["term_id"], row["genes"])
            source_by_id.setdefault(row["term_id"], source)
        frame_catalog, _ = _enrichment_term_catalog(config, frame)
        for item in frame_catalog:
            term_id = str(item.get("id", ""))
            if not term_id or term_id in catalog_ids:
                continue
            catalog_ids.add(term_id)
            chord_catalog.append({**item, "genes": genes_by_id.get(term_id, []), "source": source_by_id.get(term_id, source)})
    if not selected_terms:
        note = "No significant terms contain member genes for the automatic chord view. Choose tested terms manually to inspect their relationships."
        empty = go.Figure()
        empty.update_layout(
            title={"text": ""},
            meta=_enrichment_plot_meta(
                "enrichment_gene_term_chord", chord_catalog, cutoff, [], 16,
                bra_chord_relationships=[], bra_bounded_note=note,
                bra_chord_gene_limit=max(12, min(30, int(config.get("gene_term_chord_max_genes", 26) or 26))),
            ),
            xaxis={"visible": False, "range": [-1.72, 1.48], "scaleanchor": "y", "scaleratio": 1, "fixedrange": False},
            yaxis={"visible": False, "range": [-1.38, 1.38], "fixedrange": False},
            annotations=[{"name": "BRA_CHORD_NOTE", "xref": "paper", "yref": "paper", "x": .5, "y": .5, "text": note, "showarrow": False, "font": {"size": 11, "color": "#516459"}}],
            hovermode="closest", showlegend=False, height=820, margin={"l": 118, "r": 118, "t": 24, "b": 52},
        )
        write_plot(empty, output_dir / "enrichment_gene_term_chord_interactive.html")
        return ["enrichment_gene_term_chord_interactive.html"]

    fold_changes: dict[str, float] = {}
    result_file = str(config.get("result_file") or "").strip().strip('"')
    if result_file and Path(result_file).is_file():
        try:
            de = read_table(result_file)
            gene_col = first_existing(de, ["gene_id", "GeneID", "gene", "locus_tag", "ID"])
            fold_col = first_existing(de, ["log2FoldChange", "logFC", "log2_fc", "fold_change"])
            if gene_col and fold_col:
                fold_changes = {
                    str(gene): abs(float(value))
                    for gene, value in zip(de[gene_col], pd.to_numeric(de[fold_col], errors="coerce"))
                    if str(gene).strip() and pd.notna(value)
                }
        except Exception:
            fold_changes = {}
    frequency = Counter(gene for row in selected_terms for gene in row["genes"])
    natural = lambda value: [int(part) if part.isdigit() else part.casefold() for part in re.split(r"(\d+)", str(value))]
    ranked_genes = sorted(frequency, key=lambda gene: (-frequency[gene], -fold_changes.get(gene, 0.0), natural(gene)))
    gene_cap = max(12, min(30, int(config.get("gene_term_chord_max_genes", 26) or 26)))
    rank = {gene: i for i, gene in enumerate(ranked_genes)}
    representatives = dict.fromkeys(min(row["genes"], key=rank.__getitem__) for row in selected_terms)
    displayed_genes = list(dict.fromkeys([*representatives, *ranked_genes]))[:max(gene_cap, len(representatives))]
    displayed_set = set(displayed_genes)
    displayed_terms = [row for row in selected_terms if displayed_set.intersection(row["genes"])]
    if not displayed_terms or not displayed_genes:
        return []

    chord_radius, chord_label_radius = 1.12, 1.18
    chord_term_link_radius = chord_radius - .032

    def arc(angle: float, span: float, radius: float = chord_radius, points: int = 20) -> tuple[list[float], list[float]]:
        angles = np.linspace(angle - span / 2, angle + span / 2, points)
        radians = np.deg2rad(angles)
        return (radius * np.cos(radians)).tolist(), (radius * np.sin(radians)).tolist()

    def rgba(colour: str, alpha: float) -> str:
        match = re.fullmatch(r"#([0-9a-fA-F]{2})([0-9a-fA-F]{2})([0-9a-fA-F]{2})", str(colour))
        if not match:
            return f"rgba(86,112,98,{alpha})"
        return f"rgba({int(match.group(1),16)},{int(match.group(2),16)},{int(match.group(3),16)},{alpha})"

    def label_lane(items: list[dict], minimum: float = -1.14, maximum: float = 1.14) -> dict[str, float]:
        gap = .008
        placed = [
            {**item, "half": .035 + .028 * max(0, int(item.get("lines", 1)) - 1)}
            for item in items
        ]
        placed.sort(key=lambda item: item["source_y"])
        if not placed:
            return {}
        placed[0]["y"] = max(placed[0]["source_y"], minimum + placed[0]["half"])
        for index in range(1, len(placed)):
            previous, current = placed[index - 1], placed[index]
            current["y"] = max(current["source_y"], previous["y"] + previous["half"] + gap + current["half"])
        overflow = placed[-1]["y"] + placed[-1]["half"] - maximum
        if overflow > 0:
            for item in placed:
                item["y"] -= overflow
        for index in range(len(placed) - 2, -1, -1):
            current, following = placed[index], placed[index + 1]
            current["y"] = min(current["y"], following["y"] - following["half"] - gap - current["half"])
        underflow = minimum - (placed[0]["y"] - placed[0]["half"])
        if underflow > 0:
            for item in placed:
                item["y"] += underflow
        return {str(item["key"]): float(item["y"]) for item in placed}

    def label_lane_extent(items: list[dict]) -> float:
        gap = .008
        total = sum(2 * (.035 + .028 * max(0, int(item.get("lines", 1)) - 1)) for item in items)
        total += gap * max(0, len(items) - 1)
        return max(1.14, total / 2)

    term_angles = np.linspace(100, 260, len(displayed_terms)) if len(displayed_terms) > 1 else np.asarray([180.0])
    gene_angles = np.linspace(-80, 80, len(displayed_genes)) if len(displayed_genes) > 1 else np.asarray([0.0])
    term_span = min(14.0, 132.0 / max(1, len(displayed_terms)))
    gene_span = min(10.0, 132.0 / max(1, len(displayed_genes)))
    gene_colours = px.colors.qualitative.Plotly
    colour_by_gene = {
        gene: gene_colours[sum((index + 1) * ord(character) for index, character in enumerate(str(gene))) % len(gene_colours)]
        for gene in displayed_genes
    }
    term_angle = {row["term_id"]: float(angle) for row, angle in zip(displayed_terms, term_angles)}
    gene_angle = {gene: float(angle) for gene, angle in zip(displayed_genes, gene_angles)}
    figure = go.Figure()
    linked_terms_by_gene: dict[str, list[dict]] = defaultdict(list)
    for row in displayed_terms:
        for gene in row["genes"]:
            if gene in displayed_set:
                linked_terms_by_gene[gene].append(row)

    # Draw all relationships for one gene in one WebGL trace.  This keeps the
    # permanent trace count proportional to displayed genes rather than to the
    # much larger number of gene-term relationships.
    relationships: list[list[object]] = []
    for gene in displayed_genes:
        gene_radians = math.radians(gene_angle[gene])
        gene_point = np.asarray([chord_radius * math.cos(gene_radians), chord_radius * math.sin(gene_radians)])
        link_x: list[float | None] = []
        link_y: list[float | None] = []
        linked = linked_terms_by_gene.get(gene, [])
        for row in linked:
            term_radians = math.radians(term_angle[row["term_id"]])
            term_point = np.asarray([chord_term_link_radius * math.cos(term_radians), chord_term_link_radius * math.sin(term_radians)])
            control_gene, control_term = gene_point * .28, term_point * .28
            t = np.linspace(0, 1, 24)
            curve = ((1-t)[:,None]**3 * gene_point + 3*((1-t)[:,None]**2)*t[:,None]*control_gene + 3*(1-t)[:,None]*(t[:,None]**2)*control_term + (t[:,None]**3)*term_point)
            link_x.extend(curve[:, 0].tolist() + [None])
            link_y.extend(curve[:, 1].tolist() + [None])
            relationships.append([row["term_id"], gene, float(term_angle[row["term_id"]]), float(gene_angle[gene])])
        if link_x:
            figure.add_trace(go.Scattergl(
                x=link_x, y=link_y, mode="lines",
                line={"color": colour_by_gene[gene], "width": 2.4},
                opacity=.42, hoverinfo="skip", showlegend=False,
                meta={"bra_role": "chord_gene_links", "bra_gene": gene,
                      "bra_terms": [row["term_id"] for row in linked]},
            ))

    for row in displayed_terms:
        angle = term_angle[row["term_id"]]
        x, y = arc(angle, term_span)
        payload = ["BRA_SELECTION", row["term_id"], row["term_name"], "/".join(row["genes"]), row["adjusted_p"], row["source"], len(row["genes"])]
        figure.add_trace(go.Scatter(
            x=x, y=y, mode="lines", line={"color": "#34483c", "width": 14},
            customdata=[payload for _ in x],
            hovertemplate="<b>%{customdata[2]}</b><br>%{customdata[1]}<br>%{customdata[5]}<br>Adjusted p %{customdata[4]:.3g}<br>Genes %{customdata[6]}<extra>Click to show members</extra>",
            showlegend=False, meta={"bra_role": "chord_term_sector", "bra_term": row["term_id"]},
        ))

    for gene in displayed_genes:
        angle = gene_angle[gene]
        colour = colour_by_gene[gene]
        x, y = arc(angle, gene_span)
        linked = linked_terms_by_gene.get(gene, [])
        payload = ["BRA_SELECTION", f"gene:{gene}", gene, gene, "/".join(row["term_id"] for row in linked), len(linked)]
        figure.add_trace(go.Scatter(
            x=x, y=y, mode="lines", line={"color": colour, "width": 14},
            customdata=[payload for _ in x],
            hovertemplate="<b>%{customdata[2]}</b><br>Linked terms %{customdata[5]}<extra>Click to inspect this gene</extra>",
            showlegend=False, meta={"bra_role": "chord_gene_sector", "bra_gene": gene},
        ))

    chord_annotations: list[dict] = []
    term_labels: list[dict] = []
    for row in displayed_terms:
        angle = term_angle[row["term_id"]]
        radians = math.radians(angle)
        text = _wrap_full_plot_label(row["term_name"], 30)
        term_labels.append({"key": row["term_id"], "text": text, "source_x": chord_label_radius * math.cos(radians), "source_y": chord_label_radius * math.sin(radians), "lines": max(1, text.count("<br>") + 1)})
    gene_labels: list[dict] = []
    for gene in displayed_genes:
        angle = gene_angle[gene]
        radians = math.radians(angle)
        gene_labels.append({"key": gene, "text": gene, "source_x": chord_label_radius * math.cos(radians), "source_y": chord_label_radius * math.sin(radians), "lines": 1})
    lane_extent = max(label_lane_extent(term_labels), label_lane_extent(gene_labels))
    term_label_y = label_lane(term_labels, -lane_extent, lane_extent)
    gene_label_y = label_lane(gene_labels, -lane_extent, lane_extent)
    leader_x: list[float | None] = []
    leader_y: list[float | None] = []
    for label in term_labels:
        y = term_label_y[str(label["key"])]
        leader_x.extend([label["source_x"], -1.20, -1.26, None])
        leader_y.extend([label["source_y"], y, y, None])
        chord_annotations.append({"name": f"BRA_CHORD_TERM_LABEL::{label['key']}", "xref": "x", "yref": "y", "x": -1.29, "y": y, "text": label["text"], "showarrow": False, "textangle": 0, "xanchor": "right", "yanchor": "middle", "align": "right", "font": {"size": 7.5, "color": "#34483c"}})
    for label in gene_labels:
        y = gene_label_y[str(label["key"])]
        leader_x.extend([label["source_x"], 1.20, 1.26, None])
        leader_y.extend([label["source_y"], y, y, None])
        chord_annotations.append({"name": f"BRA_CHORD_GENE_LABEL::{label['key']}", "xref": "x", "yref": "y", "x": 1.29, "y": y, "text": label["text"], "showarrow": False, "textangle": 0, "xanchor": "left", "yanchor": "middle", "align": "left", "font": {"size": 7.5, "color": "#34483c"}})
    figure.add_trace(go.Scattergl(
        x=leader_x, y=leader_y, mode="lines",
        line={"color": "rgba(69,83,75,.62)", "width": 1},
        hoverinfo="skip", showlegend=False,
        meta={"bra_role": "chord_label_leaders"},
    ))
    figure.add_trace(go.Scattergl(
        x=[], y=[], mode="lines", line={"color": "#7b2cbf", "width": 4.2},
        opacity=0, hoverinfo="skip", showlegend=False,
        meta={"bra_role": "chord_selection_overlay"},
    ))

    bounded = len(displayed_terms) < len(ranked_terms) or len(displayed_genes) < len(ranked_genes)
    note = f"Displayed subset: {len(displayed_terms)} of {len(ranked_terms)} significant terms and {len(displayed_genes)} of {len(ranked_genes)} member genes." if bounded else "All significant terms and member genes fit the relationship view."
    chord_annotations.append({"name": "BRA_CHORD_NOTE", "xref": "paper", "yref": "paper", "x": .5, "y": -.04, "text": note, "showarrow": False, "font": {"size": 10, "color": "#516459"}})
    figure.update_layout(
        title={"text": ""},
        meta=_enrichment_plot_meta(
            "enrichment_gene_term_chord", chord_catalog, cutoff,
            [row["term_id"] for row in displayed_terms], 16,
            bra_chord_relationships=relationships, bra_bounded_note=note,
            bra_chord_gene_limit=gene_cap,
        ),
        xaxis={"visible": False, "range": [-1.58, 1.58], "scaleanchor": "y", "scaleratio": 1, "fixedrange": False},
        yaxis={"visible": False, "range": [-lane_extent - .12, lane_extent + .12], "fixedrange": False},
        annotations=chord_annotations,
        hovermode="closest", showlegend=False, height=860, margin={"l": 28, "r": 28, "t": 24, "b": 52},
    )
    write_plot(figure, output_dir / "enrichment_gene_term_chord_interactive.html")
    return ["enrichment_gene_term_chord_interactive.html"]


def _go_dag_focus_context(result: pd.DataFrame, nodes: pd.DataFrame, edges: pd.DataFrame, mapping: pd.DataFrame, output_dir: Path) -> list[str]:
    graphs = _go_graphs(nodes, edges)
    term_names = dict(zip(nodes["GO_ID"].astype(str), nodes["term"].astype(str)))
    branch_by_term = dict(zip(nodes["GO_ID"].astype(str), nodes["ontology"].astype(str)))
    result_id = first_existing(result, ["ID", "term_id", "pathway"])
    padj_col = first_existing(result, ["p.adjust", "padj", "FDR", "qvalue"])
    p_col = first_existing(result, ["pvalue", "PValue"]) or padj_col
    if not result_id or not padj_col:
        return []
    work = result.copy(); work[result_id] = work[result_id].astype(str); work[padj_col] = pd.to_numeric(work[padj_col], errors="coerce")
    if p_col: work[p_col] = pd.to_numeric(work[p_col], errors="coerce")
    result_lookup = work.set_index(result_id, drop=False).to_dict(orient="index")
    map_branch = mapping.copy(); map_branch["ontology"] = map_branch["term_id"].map(branch_by_term)
    level_rows: list[dict] = []; focus_rows: list[dict] = []; branch_payload: dict[str, dict] = {}
    for branch in ("BP", "MF", "CC"):
        graph = graphs[branch]
        if graph.number_of_nodes() == 0: continue
        root = GO_ROOTS[branch]; levels = _go_levels(graph, root)
        branch_map = map_branch.loc[map_branch["ontology"].eq(branch) & map_branch["term_id"].isin(levels)].copy()
        if not branch_map.empty:
            branch_map["level"] = branch_map["term_id"].map(levels)
            for level, frame in branch_map.groupby("level", dropna=True):
                level_rows.append({"ontology": branch, "level": int(level), "annotation_count": int(len(frame)), "unique_terms": int(frame["term_id"].nunique()), "unique_genes": int(frame["gene_id"].nunique()), "genes": "/".join(sorted(set(frame["gene_id"].astype(str))))})
        candidates = work.loc[work[result_id].map(branch_by_term).eq(branch)].sort_values(padj_col, na_position="last", kind="stable")
        if candidates.empty: continue
        qcut = candidates.loc[candidates[padj_col].le(0.05)]
        selected = (qcut if not qcut.empty else candidates).head(18)[result_id].astype(str).tolist()
        include: set[str] = set(selected)
        for term in selected:
            if term in graph: include.update(nx.ancestors(graph, term))
        if len(include) > 220:
            pruned: set[str] = set(selected)
            for term in selected:
                if root in graph and term in graph:
                    try:
                        for path in nx.all_simple_paths(graph, root, term, cutoff=max(levels.get(term, 1), 1)):
                            pruned.update(path)
                            if len(pruned) >= 220: break
                    except Exception: pass
                if len(pruned) >= 220: break
            include = pruned
        sub = graph.subgraph(include).copy()
        groups: dict[int, list[str]] = defaultdict(list)
        for node in sub.nodes(): groups[int(levels.get(node, 0))].append(node)
        positions: dict[str, tuple[float, float]] = {}
        max_width=max((len(v) for v in groups.values()), default=1)
        for level in sorted(groups):
            items = sorted(groups[level], key=lambda x: (term_names.get(x, x).casefold(), x))
            # Wider coordinates plus the iframe's internal scroll area prevent labels
            # from being compressed into one unreadable column.
            xs = [0.0] if len(items)==1 else np.linspace(-max(1.0,max_width/5), max(1.0,max_width/5), len(items)).tolist()
            for x, node in zip(xs, items): positions[node]=(float(x), -float(level)*1.35)
        direct_sets = branch_map.groupby("term_id")["gene_id"].apply(lambda s: set(s.astype(str))).to_dict() if not branch_map.empty else {}
        node_genes: dict[str, set[str]] = {}
        for node in sub.nodes():
            descendants = nx.descendants(graph, node) | {node}
            genes: set[str] = set()
            for term in descendants: genes.update(direct_sets.get(term, set()))
            node_genes[node] = genes
        # Normalize each ontology independently so a shallow/narrow branch does
        # not retain the arbitrary compact width produced by its widest level.
        # The axis range can then use a consistently tight pad while labels
        # remain free to overflow at the outer nodes.
        raw_x_values = [coordinate[0] for coordinate in positions.values()]
        raw_x_min, raw_x_max = (min(raw_x_values), max(raw_x_values)) if raw_x_values else (-1.0, 1.0)
        raw_x_span = raw_x_max - raw_x_min
        if raw_x_span > 1e-12:
            positions = {
                node: (-1.0 + 2.0 * (coordinate[0] - raw_x_min) / raw_x_span, coordinate[1])
                for node, coordinate in positions.items()
            }
        else:
            positions = {node: (0.0, coordinate[1]) for node, coordinate in positions.items()}
        x_values = [coordinate[0] for coordinate in positions.values()]
        x_min, x_max = (min(x_values), max(x_values)) if x_values else (-1.0, 1.0)
        x_span = max(1.0, x_max - x_min)
        y_values = [coordinate[1] for coordinate in positions.values()]
        y_min, y_max = (min(y_values), max(y_values)) if y_values else (-1.0, 0.0)
        y_span = max(1.0, y_max - y_min)
        # Positions now occupy the same full-width span for every non-degenerate
        # branch, so only a small marker/label pad is required.
        x_padding = max(0.10, x_span * 0.06)
        # Plotly retains the preceding branch's axis range when traces are
        # switched with restyle. Store a compact range per ontology: the former
        # fixed 0.8-unit pad consumed more vertical space than a complete level
        # in shallow DAGs, leaving enriched terms above a large blank region.
        # Labels may overflow the axes, so a small proportional pad is enough.
        y_padding = max(0.25, y_span * 0.08)
        branch_payload[branch] = {
            "graph": sub, "positions": positions, "levels": levels,
            "selected": set(selected), "node_genes": node_genes,
            "x_range": [x_min - x_padding, x_max + x_padding],
            "y_range": [y_min - y_padding, y_max + y_padding],
        }
        for node in sub.nodes():
            row = result_lookup.get(node, {}); q = pd.to_numeric(pd.Series([row.get(padj_col)]), errors="coerce").iloc[0] if row else np.nan; pv = pd.to_numeric(pd.Series([row.get(p_col)]), errors="coerce").iloc[0] if row and p_col else np.nan
            focus_rows.append({"ontology": branch, "GO_ID": node, "term": term_names.get(node,node), "level": int(levels.get(node,0)), "is_reported_term": node in result_lookup, "is_focus_term": node in set(selected), "adjusted_p": q, "pvalue": pv, "mapped_genes": len(node_genes[node]), "genes": "/".join(sorted(node_genes[node]))})
    if not branch_payload: return []
    pd.DataFrame(level_rows).to_csv(output_dir / "go_level_distribution.tsv", sep="\t", index=False)
    pd.DataFrame(focus_rows).to_csv(output_dir / "go_dag_focus_nodes.tsv", sep="\t", index=False)

    fig = make_subplots(rows=1, cols=2, column_widths=[0.78,0.22], horizontal_spacing=0.06)
    for branch in ("BP","MF","CC"):
        payload=branch_payload.get(branch)
        if not payload: continue
        sub=payload["graph"]; pos=payload["positions"]; selected=payload["selected"]; node_genes=payload["node_genes"]
        label_priorities = {
            node: float(pd.to_numeric(pd.Series([result_lookup.get(node, {}).get(padj_col)]), errors="coerce").iloc[0])
            for node in selected
        }
        visible_labels = _adaptive_dag_labels(selected, pos, term_names, label_priorities, maximum=12)
        edge_x=[]; edge_y=[]
        for parent,child in sub.edges():
            if parent in pos and child in pos:
                x0,y0=pos[parent]; x1,y1=pos[child]; edge_x.extend([x0,x1,None]); edge_y.extend([y0,y1,None])
        fig.add_trace(go.Scatter(x=edge_x,y=edge_y,mode="lines",line={"width":1,"color":"rgba(70,70,70,.34)"},hoverinfo="skip",showlegend=False,visible=branch=="BP",meta={"bra_view":"dag","bra_branch":branch,"bra_role":"edges"}),row=1,col=1)
        for node_list,is_query in (([n for n in sub.nodes() if n not in selected],False),([n for n in sub.nodes() if n in selected],True)):
            xs=[];ys=[];hover=[];texts=[];text_positions=[];scores=[];sizes=[];custom=[]
            for node in node_list:
                x,y=pos[node]; xs.append(x);ys.append(y); row=result_lookup.get(node,{}); q=pd.to_numeric(pd.Series([row.get(padj_col)]),errors="coerce").iloc[0] if row else np.nan; score=float(-math.log10(max(float(q),np.finfo(float).tiny))) if np.isfinite(q) and q>=0 else 0.0; scores.append(score)
                genes=sorted(node_genes.get(node,set())); gc=len(genes); sizes.append(13+min(14,math.sqrt(max(0,gc))*1.35)); name=term_names.get(node,node)
                hover.append(f"<b>{name}</b><br>{node}<br>{GO_BRANCH_NAMES[branch]}<br>Level {payload['levels'].get(node,0)}<br>Mapped genes {gc}"+(f"<br>Adjusted p {q:.3g}" if np.isfinite(q) else "")+"<br><b>Click to show genes/proteins in the linked spreadsheet</b>")
                # Ancestors remain clean markers. Only enriched terms receive short,
                # wrapped labels; the complete text is always available on hover.
                label, placement = visible_labels.get(node, ("", "top right")) if is_query else ("", "top center")
                texts.append(label)
                text_positions.append(placement)
                custom.append(["BRA_SELECTION",node,name,"/".join(genes)])
            marker={"size":sizes,"symbol":"square" if is_query else "circle","line":{"width":1,"color":"#444"}}
            if is_query: marker.update({"color":scores,"colorscale":"YlOrRd","showscale":True,"colorbar":{"title":{"text":"−log₁₀ adjusted p","side":"right"},"x":1.07,"xanchor":"left","y":.50,"yanchor":"middle","len":.62,"thickness":14}})
            else: marker.update({"color":"#fff3a6"})
            fig.add_trace(go.Scatter(x=xs,y=ys,mode="markers+text" if is_query else "markers",marker=marker,text=texts,textposition=text_positions,textfont={"size":10},cliponaxis=False,customdata=custom,hovertext=hover,hoverinfo="text",name="Enriched terms" if is_query else "Ancestors",showlegend=True,visible=branch=="BP",meta={"bra_view":"dag","bra_branch":branch,"bra_role":"focus" if is_query else "ancestor"}),row=1,col=1)
        context=pd.DataFrame(level_rows); context=context.loc[context["ontology"].eq(branch)].sort_values("level") if not context.empty else pd.DataFrame()
        context_custom=[["BRA_SELECTION",f"GO_LEVEL_{branch}_{int(r.level)}",f"{GO_BRANCH_NAMES[branch]} · level {int(r.level)}",str(r.genes),int(r.unique_terms),int(r.unique_genes)] for r in context.itertuples()] if not context.empty else []
        fig.add_trace(go.Bar(x=context["annotation_count"] if not context.empty else [],y=context["level"] if not context.empty else [],orientation="h",marker={"color":GO_BRANCH_COLORS[branch]},selected={"marker":{"color":"#7b2cbf","opacity":1.0}},unselected={"marker":{"opacity":0.30}},customdata=context_custom,hovertemplate=f"{GO_BRANCH_NAMES[branch]}<br>GO level %{{y}}<br>Mapped annotations %{{x}}<br>Unique terms %{{customdata[4]}}<br>Unique genes %{{customdata[5]}}<extra></extra>",name=GO_BRANCH_NAMES[branch],showlegend=False,visible=False,meta={"bra_view":"context","bra_branch":branch,"bra_role":"context"}),row=1,col=2)
    branch_ranges = {branch: payload["x_range"] for branch, payload in branch_payload.items()}
    branch_y_ranges = {branch: payload["y_range"] for branch, payload in branch_payload.items()}
    fig.update_layout(title={"text":""},meta={"bra_kind":"go_dag","bra_branch_ranges":branch_ranges,"bra_branch_y_ranges":branch_y_ranges},height=900,hovermode="closest",margin={"l":64,"r":150,"t":30,"b":45},legend={"x":.01,"y":.99,"xanchor":"left","yanchor":"top","bgcolor":"rgba(255,255,255,.82)"},barmode="group")
    fig.update_xaxes(domain=[.01,.94],range=branch_ranges.get("BP"),visible=False,row=1,col=1)
    fig.update_xaxes(visible=False,row=1,col=1);fig.update_yaxes(range=branch_y_ranges.get("BP"),visible=False,row=1,col=1)
    # The context bar view expands this axis on demand.  Collapse its initial
    # domain so a hidden subplot cannot reserve horizontal DAG space.
    fig.update_xaxes(domain=[.999,1.0],visible=False,row=1,col=2)
    fig.update_yaxes(visible=False,row=1,col=2)
    fig.update_yaxes(title_text="GO level",autorange="reversed",row=1,col=2)
    fig.update_xaxes(title_text="",row=1,col=2)
    write_plot(fig,output_dir/"go_dag_interactive.html")
    return ["go_dag_interactive.html"]


def _go_annotation_landscape(config: dict, nodes: pd.DataFrame, edges: pd.DataFrame, mapping: pd.DataFrame, output_dir: Path) -> list[str]:
    graphs=_go_graphs(nodes,edges); branch_by_term=dict(zip(nodes["GO_ID"].astype(str),nodes["ontology"].astype(str))); term_name=dict(zip(nodes["GO_ID"].astype(str),nodes["term"].astype(str)))
    levels_by_branch={branch:_go_levels(graphs[branch],GO_ROOTS[branch]) for branch in ("BP","MF","CC")}
    map_work=mapping.copy(); map_work["ontology"]=map_work["term_id"].map(branch_by_term); map_work["level"]=[levels_by_branch.get(str(branch),{}).get(str(term),np.nan) for term,branch in zip(map_work["term_id"],map_work["ontology"])]
    level_summary=map_work.dropna(subset=["ontology","level"]).groupby(["ontology","level"],as_index=False).agg(annotation_count=("gene_id","size"),unique_terms=("term_id","nunique"),unique_genes=("gene_id","nunique"))
    if not level_summary.empty: level_summary["level"]=level_summary["level"].astype(int); level_summary.to_csv(output_dir/"go_level_distribution.tsv",sep="\t",index=False)
    category_rows=[]; category_gene_sets: dict[tuple[str,str], set[str]] = defaultdict(set); term_categories: dict[str, list[str]] = {}
    for branch in ("BP","MF","CC"):
        graph=graphs[branch];root=GO_ROOTS[branch]
        if root not in graph: continue
        ancestor_categories={}; root_children=set(graph.successors(root)); branch_rows=map_work.loc[map_work["ontology"].eq(branch)];weights=defaultdict(float)
        for _,row in branch_rows.iterrows():
            term=str(row["term_id"])
            if term not in graph: continue
            if term not in ancestor_categories: ancestor_categories[term]=sorted(root_children & (set(nx.ancestors(graph,term))|{term}))
            categories=ancestor_categories[term]; term_categories[term]=categories or ["OTHER"]
            gene=str(row["gene_id"])
            if not categories: weights["OTHER"]+=1.0; category_gene_sets[(branch,"OTHER")].add(gene)
            else:
                share=1.0/len(categories)
                for cat in categories: weights[cat]+=share; category_gene_sets[(branch,cat)].add(gene)
        total=sum(weights.values()) or 1.0
        for cat,weight in sorted(weights.items(),key=lambda item:item[1],reverse=True): category_rows.append({"ontology":branch,"category_id":cat,"category_name":"Other / unclassified" if cat=="OTHER" else term_name.get(cat,cat),"annotation_weight":weight,"percent":100.0*weight/total,"genes":"/".join(sorted(category_gene_sets.get((branch,cat),set())))})
    category_summary=pd.DataFrame(category_rows)
    if not category_summary.empty: category_summary.to_csv(output_dir/"go_category_summary.tsv",sep="\t",index=False)
    lengths=_discover_gene_lengths(config); gene_length_summary=pd.DataFrame()
    if not lengths.empty:
        distinct=map_work.dropna(subset=["ontology"]).drop_duplicates(["gene_id","term_id"]); total_counts=distinct.groupby("gene_id")["term_id"].nunique().rename("go_term_count"); branch_counts=distinct.pivot_table(index="gene_id",columns="ontology",values="term_id",aggfunc="nunique",fill_value=0);gene_length_summary=lengths.merge(total_counts,left_on="gene_id",right_index=True,how="inner")
        for branch in ("BP","MF","CC"): gene_length_summary[f"{branch}_term_count"]=gene_length_summary["gene_id"].map(branch_counts[branch] if branch in branch_counts.columns else {}).fillna(0).astype(int)
        gene_length_summary.to_csv(output_dir/"go_gene_length_annotations.tsv",sep="\t",index=False)

    fig=go.Figure()
    gene_annotations=[]; gene_length_bin_genes: list[list[str]] = []
    if not gene_length_summary.empty:
        bins=min(80,max(20,int(math.sqrt(len(gene_length_summary))*2))); lengths_array=pd.to_numeric(gene_length_summary["length_bp"],errors="coerce").to_numpy(dtype=float); edges=np.histogram_bin_edges(lengths_array,bins=bins); mids=(edges[:-1]+edges[1:])/2; values=[]; custom=[]
        for i,(left,right) in enumerate(zip(edges[:-1],edges[1:])):
            mask=(lengths_array>=left)&((lengths_array<=right) if i==len(edges)-2 else (lengths_array<right)); frame=gene_length_summary.loc[mask]; total=float(pd.to_numeric(frame["go_term_count"],errors="coerce").fillna(0).sum()); bin_genes=sorted(set(frame["gene_id"].astype(str))); genes="/".join(bin_genes); gene_length_bin_genes.append(bin_genes); values.append(total); custom.append(["BRA_SELECTION",f"GENE_LENGTH_{int(round(left))}_{int(round(right))}",f"Gene length {int(round(left))}–{int(round(right))} bp",genes])
        fig.add_trace(go.Bar(x=mids,y=values,width=np.diff(edges)*.92,marker={"color":"#5a3d7a"},selected={"marker":{"color":"#7b2cbf","opacity":1.0}},unselected={"marker":{"opacity":0.30}},customdata=custom,hovertemplate="Gene length %{x:.0f} bp<br>Total GO annotations %{y:.0f}<extra></extra>",visible=True,showlegend=False,meta={"bra_view":"gene_length","bra_role":"gene_length"}))
    else:
        # Keep a tiny invisible trace so the view remains selectable and place the
        # status message in the top margin rather than over the graph itself.
        fig.add_trace(go.Scatter(x=[],y=[],mode="markers",visible=True,showlegend=False,meta={"bra_view":"gene_length"}))
        gene_annotations=[{"xref":"paper","yref":"paper","x":.5,"y":1.04,"text":"Gene lengths were unavailable for this result.<br>Use a matching RNA-processing reference or coordinate table.","showarrow":False,"font":{"size":11,"color":"#66736b"},"xanchor":"center"}]
    category_annotations=[]
    domains=[(0.00,0.31),(0.345,0.655),(0.69,1.00)]
    for idx,branch in enumerate(("CC","BP","MF")):
        subset=category_summary.loc[category_summary["ontology"].eq(branch)].copy() if not category_summary.empty else pd.DataFrame()
        if not subset.empty:
            subset=subset.sort_values("annotation_weight",ascending=False); keep=subset.head(7).copy(); remainder=subset.iloc[7:]
            if not remainder.empty:
                remainder_genes=set();
                for raw in remainder.get("genes",pd.Series(dtype=str)).fillna("").astype(str): remainder_genes.update(parse_gene_set(raw))
                collapsed_ids=set(remainder["category_id"].astype(str))
                for term,categories in list(term_categories.items()):
                    if branch_by_term.get(term)==branch and collapsed_ids.intersection(categories):
                        term_categories[term]=list(dict.fromkeys(["OTHER_SMALL" if category in collapsed_ids else category for category in categories]))
                keep=pd.concat([keep,pd.DataFrame([{"ontology":branch,"category_id":"OTHER_SMALL","category_name":"Other categories","annotation_weight":remainder["annotation_weight"].sum(),"percent":remainder["percent"].sum(),"genes":"/".join(sorted(remainder_genes))}])],ignore_index=True)
            pie_custom=[["BRA_SELECTION",str(r.category_id),str(r.category_name),str(getattr(r,"genes",""))] for r in keep.itertuples()]
            fig.add_trace(go.Pie(labels=keep["category_name"],values=keep["annotation_weight"],customdata=pie_custom,hole=.28,textinfo="percent",textposition="inside",insidetextfont={"size":11},hovertemplate="%{label}<br>Annotation share %{percent}<extra></extra>",name=branch,showlegend=False,sort=False,domain={"x":list(domains[idx]),"y":[.08,.93]},visible=False,meta={"bra_view":"categories","bra_role":"category"}))
        else:
            fig.add_trace(go.Pie(labels=["No mapped terms"],values=[1],textinfo="label",marker={"colors":["#eeeeee"]},showlegend=False,hoverinfo="skip",domain={"x":list(domains[idx]),"y":[.08,.93]},visible=False,meta={"bra_view":"categories"}))
        category_annotations.append({"xref":"paper","yref":"paper","x":sum(domains[idx])/2,"y":.98,"text":f"C{idx+1}. {GO_BRANCH_NAMES[branch]}","showarrow":False,"font":{"size":13},"xanchor":"center"})
    term_genes = {str(term): sorted(set(frame["gene_id"].astype(str))) for term, frame in map_work.groupby("term_id")}
    fig.update_layout(title={"text":""},meta={"bra_kind":"go_landscape","bra_gene_annotations":gene_annotations,"bra_category_annotations":category_annotations,"bra_term_genes":term_genes,"bra_gene_length_bin_genes":gene_length_bin_genes,"bra_term_categories":term_categories},height=760,margin={"l":90,"r":45,"t":55,"b":110},xaxis={"title":{"text":"Gene length (bp)","standoff":18},"visible":True,"automargin":True,"showgrid":False},yaxis={"title":{"text":"Number of GO annotations","standoff":14},"visible":True,"automargin":True,"showgrid":False})
    write_plot(fig,output_dir/"go_annotation_landscape_interactive.html")
    return ["go_annotation_landscape_interactive.html"]


def _go_semantic_similarity(result: pd.DataFrame, nodes: pd.DataFrame, edges: pd.DataFrame, mapping: pd.DataFrame, output_dir: Path, config: dict) -> list[str]:
    result_id = first_existing(result, ["ID", "term_id", "pathway"])
    padj_col = first_existing(result, ["p.adjust", "padj", "FDR", "qvalue"])
    if not result_id or not padj_col or result.empty:
        return []
    methods = ["Lin", "Wang", "Resnik", "Rel", "Jiang"]
    display_names = {"Lin": "Lin", "Wang": "Wang", "Resnik": "Resnik", "Rel": "Rel", "Jiang": "Jiang"}
    explanations = {
        "Lin": "Information-content based; balanced general-purpose default.",
        "Wang": "GO graph/topology based; useful when structural relationships are emphasized.",
        "Resnik": "Similarity from shared information content and the most informative common ancestor.",
        "Rel": "Information-content similarity with a relevance/specificity correction.",
        "Jiang": "Information-content distance converted to similarity; often separation-sensitive.",
    }
    branch_by_term = dict(zip(nodes["GO_ID"].astype(str), nodes["ontology"].astype(str)))
    term_name = dict(zip(nodes["GO_ID"].astype(str), nodes["term"].astype(str)))
    work = result.copy(); work[result_id] = work[result_id].astype(str); work[padj_col] = pd.to_numeric(work[padj_col], errors="coerce")
    work = work.loc[work[result_id].isin(branch_by_term)].sort_values(padj_col, na_position="last", kind="stable")
    if len(work) < 2:
        return []
    maximum = max(6, min(10, int(config.get("go_similarity_terms", 10))))
    significant = work.loc[work[padj_col].le(0.05)]
    chosen = (significant if len(significant) >= 10 else work).head(maximum).drop_duplicates(result_id)
    terms = chosen[result_id].astype(str).tolist(); q_lookup = dict(zip(work[result_id].astype(str), work[padj_col])); graphs = _go_graphs(nodes, edges)
    map_direct = mapping.loc[mapping["term_id"].isin(branch_by_term)].drop_duplicates(["gene_id", "term_id"])
    all_node_genes: dict[str, set[str]] = defaultdict(set)
    for _, row in map_direct.iterrows():
        all_node_genes[str(row["term_id"])].add(str(row["gene_id"]))
    ancestor_sets: dict[str, set[str]] = {}; information_content: dict[str, float] = {}
    for branch in ("BP", "MF", "CC"):
        graph = graphs[branch]
        if graph.number_of_nodes() == 0:
            continue
        try: topological = list(nx.topological_sort(graph))
        except nx.NetworkXUnfeasible: topological = list(graph.nodes())
        for node in reversed(topological):
            for parent in graph.predecessors(node): all_node_genes[parent].update(all_node_genes[node])
        root = GO_ROOTS[branch]; root_count = max(1, len(all_node_genes[root]))
        for node in graph.nodes():
            count = len(all_node_genes[node]); information_content[node] = max(0.0, -math.log((count + 1.0) / (root_count + 1.0)))
        ancestor_sets.update(_go_ancestor_sets(graph, [term for term in terms if branch_by_term.get(term) == branch]))
    size = len(terms); fallback = np.zeros((size, size), dtype=float)
    for left_index, left in enumerate(terms):
        fallback[left_index, left_index] = 1.0
        for right_index in range(left_index + 1, size):
            right = terms[right_index]
            if branch_by_term.get(left) != branch_by_term.get(right): similarity = 0.0
            else:
                common = ancestor_sets.get(left, {left}) & ancestor_sets.get(right, {right}); mica = max((information_content.get(node, 0.0) for node in common), default=0.0); denominator = information_content.get(left, 0.0) + information_content.get(right, 0.0); similarity = 2.0 * mica / denominator if denominator > 0 else 0.0; similarity = min(1.0, max(0.0, similarity))
            fallback[left_index, right_index] = fallback[right_index, left_index] = similarity
    support_dir = Path(config.get("go_support_dir", output_dir))
    provenance_path = support_dir / "go_semantic_provenance.json"
    try: provenance = json.loads(provenance_path.read_text(encoding="utf-8")) if provenance_path.is_file() else {}
    except (OSError, UnicodeError, json.JSONDecodeError): provenance = {}
    provenance_status = provenance.get("methods", {}) if isinstance(provenance.get("methods"), dict) else {}
    matrices: dict[str, np.ndarray] = {}
    engines: dict[str, str] = {}
    for method in methods:
        status_record = provenance_status.get(method, {}) if isinstance(provenance_status.get(method), dict) else {}
        if str(status_record.get("status", "")).casefold() in {"failed", "unavailable"}:
            continue
        candidates = [support_dir / f"go_gosemsim_matrix_{method}.tsv"]
        if method == "Lin": candidates.append(support_dir / "go_gosemsim_matrix.tsv")
        for path in candidates:
            if not path.is_file():
                continue
            try:
                table = read_result_table(path, dtype={"term_id": str}).set_index("term_id")
                if set(terms).issubset(table.index) and set(terms).issubset(table.columns):
                    matrix = table.reindex(index=terms, columns=terms).apply(pd.to_numeric, errors="coerce").to_numpy(dtype=float, copy=True)
                    if np.isfinite(matrix).any():
                        matrices[method] = matrix; engines[method] = "GOSemSim"; break
            except Exception as exc:
                print(f"WARNING: {method} GOSemSim matrix could not be loaded: {exc}")
    if not matrices:
        # Keep a useful, explicitly labelled local view when no GOSemSim output
        # exists at all; never reuse it under the other method names.
        matrices["Lin"] = fallback
        engines["Lin"] = "Python ontology fallback"
    stopwords = {"process", "activity", "regulation", "positive", "negative", "cellular", "molecular", "biological", "of", "the", "to", "in", "via", "pathway", "protein", "gene"}
    payloads: dict[str, dict] = {}; cluster_rows: list[dict] = []
    for method in methods:
        matrix = matrices.get(method)
        status_record = provenance_status.get(method, {}) if isinstance(provenance_status.get(method), dict) else {}
        if matrix is None:
            payloads[method] = {"available": False, "display_name": display_names[method], "status": str(status_record.get("error") or status_record.get("status") or "Matrix unavailable"), "explanation": explanations[method]}
            continue
        display_matrix = matrix.copy()
        cross_ontology_zero = np.zeros((size, size), dtype=bool)
        for left_index in range(size):
            if not np.isfinite(display_matrix[left_index, left_index]):
                display_matrix[left_index, left_index] = 1.0
            for right_index in range(left_index + 1, size):
                if (branch_by_term.get(terms[left_index]) != branch_by_term.get(terms[right_index])
                        and not np.isfinite(display_matrix[left_index, right_index])):
                    display_matrix[left_index, right_index] = display_matrix[right_index, left_index] = 0.0
                    cross_ontology_zero[left_index, right_index] = cross_ontology_zero[right_index, left_index] = True
        similarity_graph = nx.Graph(); similarity_graph.add_nodes_from(range(size))
        for left_index in range(size):
            for right_index in range(left_index + 1, size):
                value = display_matrix[left_index, right_index]
                if np.isfinite(value) and value >= 0.45: similarity_graph.add_edge(left_index, right_index, weight=float(value))
        try: communities = list(nx.community.greedy_modularity_communities(similarity_graph, weight="weight")) if similarity_graph.number_of_edges() else [{index} for index in range(size)]
        except Exception: communities = [{index} for index in range(size)]
        communities = sorted(communities, key=lambda community: (-len(community), min(community))); cluster_for_index: dict[int, int] = {}; cluster_labels: dict[int, str] = {}
        for cluster_id, members in enumerate(communities, start=1):
            words = Counter()
            for member in members:
                for token in re.findall(r"[A-Za-z][A-Za-z0-9-]{2,}", term_name.get(terms[member], terms[member]).casefold()):
                    if token not in stopwords: words[token] += 1
            common = [word for word, _count in words.most_common(3)]; cluster_labels[cluster_id] = " / ".join(common[:2]) if common else GO_BRANCH_NAMES.get(branch_by_term.get(terms[min(members)], ""), f"Cluster {cluster_id}")
            for member in members: cluster_for_index[member] = cluster_id
        order = sorted(range(size), key=lambda index: (cluster_for_index.get(index, 9999), branch_by_term.get(terms[index], ""), q_lookup.get(terms[index], 1.0), term_name.get(terms[index], terms[index])))
        ordered_terms = [terms[index] for index in order]; ordered_matrix = display_matrix[np.ix_(order, order)]; ordered_cross_ontology = cross_ontology_zero[np.ix_(order, order)]; labels = [term_name.get(term, term) for term in ordered_terms]; positions = list(range(1, size + 1)); custom = []
        for row_index in range(size):
            custom.append([[labels[column_index], ordered_terms[column_index], labels[row_index], ordered_terms[row_index], "Different GO ontologies — semantic similarity is not defined; displayed as 0 for visualization" if ordered_cross_ontology[row_index, column_index] else ""] for column_index in range(size)])
        for display_index, original_index in enumerate(order, start=1):
            cluster_id = cluster_for_index.get(original_index, 0); cluster_rows.append({"method":method,"order":display_index,"cluster":f"G-C{cluster_id}","cluster_label":cluster_labels.get(cluster_id,""),"term_id":terms[original_index],"term_name":term_name.get(terms[original_index],terms[original_index]),"ontology":branch_by_term.get(terms[original_index],""),"adjusted_p":q_lookup.get(terms[original_index],np.nan),"semantic_engine":engines.get(method,"GOSemSim")})
        matrix_payload = [[float(value) if np.isfinite(value) else None for value in row] for row in ordered_matrix]
        status = "fallback" if engines.get(method) == "Python ontology fallback" else str(status_record.get("status") or "complete")
        payloads[method] = {"available": True, "display_name": display_names[method], "status": status, "explanation": explanations[method], "term_ids": ordered_terms, "matrix": matrix_payload, "customdata": custom, "positions": positions, "x_ticktext": [str(value) for value in positions], "y_ticktext": [f"{index}. {_wrap_full_plot_label(label, 34)}" for index, label in enumerate(labels, start=1)]}
    if cluster_rows:
        pd.DataFrame(cluster_rows).to_csv(output_dir / "go_semantic_similarity_clusters.tsv", sep="\t", index=False)
    reference_method = next(method for method in methods if payloads[method]["available"])
    reference = payloads[reference_method]
    pd.DataFrame(reference["matrix"], index=reference["term_ids"], columns=reference["term_ids"]).rename_axis("term_id").to_csv(output_dir / "go_semantic_similarity_matrix.tsv", sep="\t")
    fig = go.Figure(go.Heatmap(z=reference["matrix"], x=reference["positions"], y=reference["positions"], customdata=reference["customdata"], zmin=0, zmax=1, colorscale="Reds", colorbar={"title":{"text":f"{reference_method} similarity","side":"right"},"x":1.035,"xanchor":"left","len":.72,"thickness":14}, hovertemplate="GO term X %{customdata[0]}<br>%{customdata[1]}<br>GO term Y %{customdata[2]}<br>%{customdata[3]}<br>Semantic similarity %{z:.3f}<br>%{customdata[4]}<extra></extra>"))
    fig.update_layout(title={"text":""},meta={"bra_kind":"go_semantic_similarity","bra_semantic_method":reference_method},height=780,margin={"l":340,"r":155,"t":58,"b":82},shapes=[])
    fig.update_xaxes(title_text="GO term number (same order as rows)",title_standoff=12,tickmode="array",tickvals=reference["positions"],ticktext=reference["x_ticktext"],tickangle=0,tickfont={"size":10},automargin=True,showgrid=False)
    fig.update_yaxes(title_text="",tickmode="array",tickvals=reference["positions"],ticktext=reference["y_ticktext"],tickfont={"size":9},autorange="reversed",automargin=True,showgrid=False)
    output_path = output_dir / "go_semantic_similarity_interactive.html"; write_plot(fig, output_path)
    encoded = json.dumps(payloads, ensure_ascii=False).replace("</", "<\\/")
    bridge = f'''<script id="braSemanticMethods" type="application/json">{encoded}</script><script>(()=>{{const datasets=JSON.parse(document.getElementById('braSemanticMethods').textContent),initialMethod={json.dumps(reference_method)};function graph(){{return document.querySelector('.js-plotly-plot')}}function apply(method){{const data=datasets[method],g=graph();if(!g||!data?.available)return false;Promise.all([Plotly.restyle(g,{{z:[data.matrix],customdata:[data.customdata],'colorbar.title.text':String(data.display_name||method)+' similarity'}},[0]),Plotly.relayout(g,{{'xaxis.tickvals':data.positions,'xaxis.ticktext':data.x_ticktext,'yaxis.tickvals':data.positions,'yaxis.ticktext':data.y_ticktext,'xaxis.showgrid':false,'yaxis.showgrid':false,'meta.bra_semantic_method':method}})]);return true;}}window.addEventListener('message',event=>{{if(event.source===window.parent&&event.data?.type==='bra-semantic-method')apply(String(event.data.method||initialMethod));}});setTimeout(()=>{{apply(initialMethod);if(window.parent!==window)window.parent.postMessage({{type:'bra-semantic-methods-ready',methods:Object.entries(datasets).map(([method,data])=>({{method,displayName:String(data?.display_name||method),available:Boolean(data?.available),status:String(data?.status||'')}}))}},'*');}},0);}})();</script>'''
    text = output_path.read_text(encoding="utf-8", errors="replace"); output_path.write_text(text.replace("<body>", "<body>" + bridge, 1), encoding="utf-8")
    return ["go_semantic_similarity_interactive.html"]


SWISSBIOPICS_LIBRARY_SCHEMA = 3
SWISSBIOPICS_CATALOGUE_URL = "https://www.swissbiopics.org/api/images"
SWISSBIOPICS_BACTERIAL_CATALOGUE = [
    {"image_id":"bacteria-rod-one-membrane","name":"Rod-shaped bacteria: one membrane (Gram+)","morphology":"rod","membrane_class":"one membrane","gram_class":"Gram+","organism":"Bacillus subtilis","taxids":["224308"],"source_url":"https://www.swissbiopics.org/api/224308/go/GO:0005737"},
    {"image_id":"bacteria-rod-two-membranes","name":"Rod-shaped bacteria: two membranes (Gram-)","morphology":"rod","membrane_class":"two membranes","gram_class":"Gram-","organism":"Escherichia coli","taxids":["83333"],"source_url":"https://www.swissbiopics.org/api/83333/go/GO:0005737"},
    {"image_id":"bacteria-filamentous-one-membrane","name":"Filamentous bacteria: one membrane (Gram+)","morphology":"filamentous","membrane_class":"one membrane","gram_class":"Gram+","organism":"Streptomyces coelicolor","taxids":["100226"],"source_url":"https://www.swissbiopics.org/api/100226/go/GO:0005737"},
    {"image_id":"bacteria-coccus-one-membrane","name":"Coccus bacteria: one membrane (Gram+)","morphology":"coccus","membrane_class":"one membrane","gram_class":"Gram+","organism":"Staphylococcus aureus","taxids":["1280"],"source_url":"https://www.swissbiopics.org/api/1280/go/GO:0005737"},
    {"image_id":"bacteria-coccus-two-membranes","name":"Coccus bacteria: two membranes (Gram-)","morphology":"coccus","membrane_class":"two membranes","gram_class":"Gram-","organism":"Chlamydia trachomatis","taxids":["813"],"source_url":"https://www.swissbiopics.org/api/813/go/GO:0005737"},
    {"image_id":"bacteria-comma-two-membranes","name":"Comma-shaped bacteria: two membranes (Gram-)","morphology":"comma shaped","membrane_class":"two membranes","gram_class":"Gram-","organism":"Vibrio cholerae","taxids":["666"],"source_url":"https://www.swissbiopics.org/api/666/go/GO:0005737"},
]


def _swissbiopics_list(value: object) -> list[str]:
    if isinstance(value, (list, tuple, set)):
        raw = value
    elif value is None:
        raw = []
    else:
        raw = re.split(r"[,;|\s]+", str(value))
    return list(dict.fromkeys(str(item).strip() for item in raw if str(item).strip()))


def _strict_json_value(value: object) -> object:
    """Return browser-safe JSON data with non-finite numeric values removed."""
    if isinstance(value, dict):
        return {str(key): _strict_json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_strict_json_value(item) for item in value]
    if isinstance(value, np.generic):
        value = value.item()
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def _strict_json_dumps(value: object) -> str:
    return json.dumps(_strict_json_value(value), ensure_ascii=False, allow_nan=False).replace("</", "<\\/")


def _swissbiopics_catalogue_entries(payload: object, base_url: str) -> list[dict]:
    """Normalize supported official/fake catalogue shapes into cache entries."""
    if isinstance(payload, dict):
        rows = next((payload.get(key) for key in ("images", "morphologies", "results", "data") if isinstance(payload.get(key), list)), None)
        if rows is None:
            rows = [dict(value, image_id=key) for key, value in payload.items() if isinstance(value, dict)]
    elif isinstance(payload, list):
        rows = payload
    else:
        rows = []
    normalized: list[dict] = []
    for index, raw in enumerate(rows):
        if not isinstance(raw, dict):
            continue
        image_id = str(raw.get("image_id") or raw.get("id") or raw.get("name") or f"image-{index + 1}").strip()
        source = str(raw.get("svg_url") or raw.get("download_url") or raw.get("url") or raw.get("source_url") or "").strip()
        if source:
            source = urllib.parse.urljoin(base_url, source)
        inline_svg = str(raw.get("inline_svg") or raw.get("svg") or "")
        if "<svg" not in inline_svg.lower():
            inline_svg = ""
        taxids = _swissbiopics_list(raw.get("taxids", raw.get("taxonomy_ids", raw.get("taxid", raw.get("taxonomy_id")))))
        go_ids = _swissbiopics_list(raw.get("go_ids", raw.get("gos", raw.get("go"))))
        sl_ids = _swissbiopics_list(raw.get("sl_ids", raw.get("locations", raw.get("subcellular_locations"))))
        name = str(raw.get("name") or raw.get("label") or raw.get("title") or image_id).strip()
        morphology = str(raw.get("morphology") or raw.get("shape") or raw.get("cell_shape") or raw.get("description") or "").strip()
        membrane_class = str(raw.get("membrane_class") or raw.get("membranes") or raw.get("membrane") or raw.get("envelope") or "").strip()
        gram_class = str(raw.get("gram_class") or raw.get("gram") or raw.get("gram_stain") or "").strip()
        normalized.append({
            "image_id": image_id, "source_url": source, "inline_svg": inline_svg,
            "taxids": taxids, "go_ids": go_ids, "sl_ids": sl_ids,
            "name": name,
            "page_id": str(raw.get("page_id") or raw.get("page") or raw.get("template_id") or image_id).strip(),
            "morphology": morphology,
            "membrane_class": membrane_class,
            "gram_class": gram_class,
            "organism": str(raw.get("organism") or raw.get("taxon") or raw.get("species") or ""),
            "category": str(raw.get("category") or raw.get("kingdom") or ""),
        })
    return normalized


def _swissbiopics_read_response(response: object, limit: int = 16 * 1024 * 1024) -> bytes:
    data = response.read(limit + 1)
    if len(data) > limit:
        raise ValueError("SwissBioPics response exceeded the 16 MB safety limit")
    return data


def _swissbiopics_native_components(svg_text: str) -> list[dict[str, object]]:
    """Read native SL structures in document order with their SVG hierarchy."""
    match = re.search(r"<svg\b[\s\S]*?</svg>", str(svg_text or ""), re.I)
    if not match:
        return []
    try:
        root = ET.fromstring(match.group(0))
    except ET.ParseError:
        return []
    components: list[dict[str, object]] = []
    seen: set[str] = set()

    def native_name(group: ET.Element) -> str:
        def visit(node: ET.Element) -> str:
            for child in list(node):
                tag = str(child.tag).rsplit("}", 1)[-1]
                classes = set(str(child.attrib.get("class", "")).split())
                if tag == "g" and "subcellular_location" in classes:
                    continue
                if "subcell_name" in classes:
                    value = " ".join("".join(child.itertext()).split())
                    if value:
                        return value
                value = visit(child)
                if value:
                    return value
            return ""

        return visit(group)

    def walk(node: ET.Element, parent_sl_id: str = "", depth: int = 0) -> None:
        tag = str(node.tag).rsplit("}", 1)[-1]
        classes = set(str(node.attrib.get("class", "")).split())
        sl_id = str(node.attrib.get("id", ""))
        is_component = tag == "g" and sl_id.startswith("SL") and "subcellular_location" in classes
        child_parent, child_depth = parent_sl_id, depth
        if is_component:
            if sl_id not in seen:
                seen.add(sl_id)
                components.append({
                    "sl_id": sl_id,
                    "name": native_name(node) or sl_id,
                    "parent_sl_id": parent_sl_id,
                    "depth": depth,
                    "document_order": len(components),
                })
            child_parent, child_depth = sl_id, depth + 1
        for child in list(node):
            walk(child, child_parent, child_depth)

    walk(root)
    return components


def _prepare_full_swissbiopics_display(svg_text: str) -> str:
    """Reveal every native cellular-location group in the display-only SVG."""
    def reveal(match: re.Match) -> str:
        tag = match.group(0)
        class_match = re.search(r"\bclass\s*=\s*([\"'])(.*?)\1", tag, re.I | re.S)
        if not class_match or "subcellular_location" not in class_match.group(2).split():
            return tag
        tag = re.sub(r"\s+display\s*=\s*([\"'])none\1", "", tag, flags=re.I)
        tag = re.sub(
            r"(\bstyle\s*=\s*([\"']))(.*?)(\2)",
            lambda style: style.group(1) + re.sub(r"(?:^|;)\s*display\s*:\s*none\s*;?", ";", style.group(3), flags=re.I).strip("; ") + style.group(4),
            tag,
            flags=re.I | re.S,
        )
        return tag

    return re.sub(r"<g\b[^>]*>", reveal, str(svg_text or ""), flags=re.I | re.S)


def sync_swissbiopics_library(
    cache_root: Path,
    *,
    catalogue: object | None = None,
    catalogue_url: str = SWISSBIOPICS_CATALOGUE_URL,
    opener=None,
    offline: bool = False,
) -> dict:
    """Incrementally maintain the local official SwissBioPics SVG library.

    Existing assets are never re-downloaded merely because another report is
    generated. Tests may supply an in-memory catalogue and opener; production
    uses the bounded bacterial catalogue above and official taxonomy-resolved
    API responses, retaining the last usable manifest when refresh is unavailable.
    """
    cache_root = Path(cache_root)
    opener = opener or urllib.request.urlopen
    manifest_path = cache_root / "library_manifest.json"
    existing: dict = {}
    if manifest_path.is_file():
        try:
            existing = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            existing = {}
    if offline and catalogue is None:
        return existing
    bounded_catalogue = False
    try:
        if catalogue is None and catalogue_url == SWISSBIOPICS_CATALOGUE_URL:
            catalogue = SWISSBIOPICS_BACTERIAL_CATALOGUE
            bounded_catalogue = True
        elif catalogue is None:
            request = urllib.request.Request(catalogue_url, headers={"User-Agent": "BacterialRNAAnalysis/SwissBioPics-library"})
            with opener(request, timeout=25) as response:
                catalogue = json.loads(_swissbiopics_read_response(response, 8 * 1024 * 1024).decode("utf-8"))
        entries = _swissbiopics_catalogue_entries(catalogue, catalogue_url)
        if not entries:
            raise ValueError("SwissBioPics catalogue contained no image records")
    except Exception as exc:
        if existing:
            existing["last_update_error"] = str(exc)
            return existing
        raise
    images_dir = cache_root / "images"
    mappings_dir = cache_root / "mappings"
    images_dir.mkdir(parents=True, exist_ok=True)
    mappings_dir.mkdir(parents=True, exist_ok=True)
    previous = {str(item.get("image_id")): item for item in existing.get("assets", []) if isinstance(item, dict)}
    assets: list[dict] = []
    now = datetime.now(timezone.utc).isoformat()
    for entry in entries:
        safe_id = re.sub(r"[^A-Za-z0-9._-]+", "_", entry["image_id"]).strip("._") or hashlib.sha256(entry["image_id"].encode()).hexdigest()[:16]
        relative = f"images/{safe_id}.svg"
        target = cache_root / relative
        old = previous.get(entry["image_id"], {})
        if not target.is_file() and old.get("local_path"):
            old_target = cache_root / str(old["local_path"])
            if old_target.is_file():
                target = old_target
                relative = str(old["local_path"]).replace("\\", "/")
        if not target.is_file():
            if entry["inline_svg"]:
                svg_bytes = entry["inline_svg"].encode("utf-8")
            elif entry["source_url"]:
                request = urllib.request.Request(entry["source_url"], headers={"User-Agent": "BacterialRNAAnalysis/SwissBioPics-library"})
                with opener(request, timeout=25) as response:
                    svg_bytes = _swissbiopics_read_response(response)
            else:
                continue
            if b"<svg" not in svg_bytes.lower():
                continue
            temporary = target.with_suffix(".tmp")
            temporary.write_bytes(svg_bytes)
            temporary.replace(target)
        try:
            svg_bytes = target.read_bytes()
        except OSError:
            continue
        if b"<svg" not in svg_bytes.lower():
            continue
        record = {key: value for key, value in entry.items() if key != "inline_svg"}
        record.update({
            "local_path": relative,
            "sha256": hashlib.sha256(svg_bytes).hexdigest(),
            "bytes": len(svg_bytes),
            "retrieved_utc": old.get("retrieved_utc", now),
            "image_license": str(entry.get("image_license") or "CC BY 4.0"),
            "package_license": "ISC",
            "native_components": _swissbiopics_native_components(svg_bytes.decode("utf-8", errors="replace")),
        })
        assets.append(record)
    manifest = {
        "schema": SWISSBIOPICS_LIBRARY_SCHEMA,
        "source_catalogue": "builtin:swissbiopics-bacterial-v1" if bounded_catalogue else catalogue_url,
        "created_utc": existing.get("created_utc", now), "updated_utc": now,
        "image_license": "CC BY 4.0", "package_license": "ISC",
        "doi": "10.1093/database/baac026", "catalogue_count": len(entries),
        "available_count": len(assets), "assets": assets,
        "resolved_snapshots": existing.get("resolved_snapshots", []),
    }
    (mappings_dir / "catalogue.json").write_text(json.dumps(entries, indent=2, ensure_ascii=False), encoding="utf-8")
    temporary = manifest_path.with_suffix(".tmp")
    temporary.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    temporary.replace(manifest_path)
    return manifest


def _swissbiopics_morphology_profile(taxid: str, organism: str = "", morphology_hint: str = "") -> dict[str, tuple[str, ...]]:
    """Return reusable morphology preferences from available taxonomy/context."""
    text = " ".join((str(organism), str(morphology_hint))).casefold()
    if str(taxid) == "31958":
        text += " amycolatopsis actinomycete filamentous gram positive one membrane"
    profiles = (
        (("amycolatopsis", "actinomycet", "streptomyces", "filamentous"), ("filamentous", "hypha", "mycel"), ("gram positive", "gram+", "one membrane", "monoderm")),
        (("bacillus", "clostr", "firmicute"), ("rod", "bacill"), ("gram positive", "gram+", "one membrane", "monoderm")),
        (("coccus", "staphyl", "streptococc"), ("coccus", "cocci", "round"), ("gram positive", "gram+", "one membrane", "monoderm")),
        (("gram negative", "gram-", "proteobacter"), (), ("gram negative", "gram-", "two membrane", "diderm")),
    )
    for triggers, shapes, envelopes in profiles:
        if any(token in text for token in triggers):
            return {"shapes": shapes, "envelopes": envelopes}
    return {"shapes": (), "envelopes": ()}


def _resolve_swissbiopics_asset(
    manifest: dict,
    cache_root: Path,
    taxid: str,
    go_ids: Iterable[str],
    *,
    organism: str = "",
    morphology_hint: str = "",
    sl_ids: Iterable[str] = (),
) -> dict | None:
    requested_go = set(map(str, go_ids))
    requested_sl = set(map(str, sl_ids))
    profile = _swissbiopics_morphology_profile(taxid, organism, morphology_hint)
    candidates: list[tuple[tuple[int, int, int, int, int, str], dict]] = []
    for asset in manifest.get("assets", []):
        if not isinstance(asset, dict):
            continue
        path = Path(cache_root) / str(asset.get("local_path", ""))
        if not path.is_file():
            continue
        taxids = set(map(str, asset.get("taxids", [])))
        # Curated morphology templates use a representative organism taxid.
        # A different bacterium may legitimately use the same morphology, so
        # retain compatible shape candidates while still preferring an exact
        # taxonomy match in the score below.
        if taxid and taxids and taxid not in taxids and not profile["shapes"]:
            continue
        descriptive = " ".join(str(asset.get(key, "")) for key in ("name", "morphology", "membrane_class", "gram_class", "organism", "category")).casefold().replace("-", " ")
        shape_score = sum(1 for token in profile["shapes"] if token.replace("-", " ") in descriptive)
        envelope_score = sum(1 for token in profile["envelopes"] if token.replace("-", " ") in descriptive)
        if profile["shapes"] and not shape_score:
            continue
        morphology_compatible = int(not profile["shapes"] or shape_score > 0)
        score = (
            morphology_compatible,
            shape_score + envelope_score,
            1 if taxid and taxid in taxids else 0,
            len(requested_go & set(map(str, asset.get("go_ids", [])))),
            len(requested_sl & set(map(str, asset.get("sl_ids", [])))),
            str(asset.get("image_id", "")),
        )
        candidates.append((score, {**asset, "resolved_path": str(path)}))
    return max(candidates, key=lambda item: item[0])[1] if candidates else None


def _resolve_swissbiopics_mapping_snapshot(
    manifest: dict, cache_root: Path, taxid: str, go_ids: Iterable[str],
) -> dict | None:
    """Return the taxid snapshot covering the greatest number of requested GO IDs."""
    requested = set(map(str, go_ids))
    candidates: list[tuple[tuple[int, int, str], dict]] = []
    for item in manifest.get("resolved_snapshots", []):
        if not isinstance(item, dict) or (taxid and str(item.get("taxid", "")) != str(taxid)):
            continue
        path = Path(cache_root) / str(item.get("local_path", ""))
        if not path.is_file():
            continue
        covered = requested & set(map(str, item.get("go_ids", [])))
        if not covered:
            continue
        resolved = {**item, "resolved_path": str(path), "covered_go_ids": sorted(covered)}
        candidates.append(((len(covered), int(covered == requested), str(item.get("retrieved_utc", ""))), resolved))
    return max(candidates, key=lambda candidate: candidate[0])[1] if candidates else None


def _swissbiopics_go_to_sl(snapshot: str, go_ids: Iterable[str]) -> dict[str, str]:
    """Read GO classes from a taxid-resolved SVG without coupling it to display morphology."""
    requested = set(map(str, go_ids))
    represented: dict[str, str] = {}
    for attributes in re.findall(r"<g\b([^>]*)>", snapshot or "", re.I):
        class_match = re.search(r"\bclass=[\"']([^\"']+)", attributes, re.I)
        sl_match = re.search(r"\bid=[\"'](SL\d+)", attributes, re.I)
        classes = set(class_match.group(1).split()) if class_match else set()
        if not sl_match:
            continue
        for go_id in requested:
            selector = "GO" + str(int(go_id.split(":", 1)[1]))
            if selector in classes:
                represented[go_id] = sl_match.group(1)
    return represented


def _register_swissbiopics_snapshot(cache_root: Path, snapshot: str, *, image_id: str, taxid: str, go_ids: list[str], source_url: str) -> dict:
    """Cache a taxid-resolved response without pretending it is a catalogue asset."""
    cache_root = Path(cache_root)
    manifest_path = cache_root / "library_manifest.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.is_file() else {}
    except (OSError, UnicodeError, json.JSONDecodeError):
        manifest = {}
    safe_id = re.sub(r"[^A-Za-z0-9._-]+", "_", image_id).strip("._") or hashlib.sha256(snapshot.encode()).hexdigest()[:16]
    relative = f"resolved/{safe_id}.svg"
    target = cache_root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.is_file():
        temporary = target.with_suffix(".tmp")
        temporary.write_text(snapshot, encoding="utf-8")
        temporary.replace(target)
    snapshots = [item for item in manifest.get("resolved_snapshots", []) if isinstance(item, dict) and str(item.get("cache_key")) != safe_id]
    snapshots.append({"cache_key": safe_id, "image_id": image_id, "source_url": source_url, "taxid": taxid, "go_ids": list(go_ids), "local_path": relative, "sha256": hashlib.sha256(snapshot.encode("utf-8")).hexdigest(), "bytes": len(snapshot.encode("utf-8")), "retrieved_utc": datetime.now(timezone.utc).isoformat()})
    assets = [item for item in manifest.get("assets", []) if isinstance(item, dict)]
    now = datetime.now(timezone.utc).isoformat()
    manifest.update({"schema": SWISSBIOPICS_LIBRARY_SCHEMA, "source_catalogue": manifest.get("source_catalogue", SWISSBIOPICS_CATALOGUE_URL), "created_utc": manifest.get("created_utc", now), "updated_utc": now, "image_license": "CC BY 4.0", "package_license": "ISC", "doi": "10.1093/database/baac026", "catalogue_count": int(manifest.get("catalogue_count", len(assets))), "available_count": len(assets), "assets": assets, "resolved_snapshots": snapshots})
    cache_root.mkdir(parents=True, exist_ok=True)
    temporary = manifest_path.with_suffix(".tmp")
    temporary.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    temporary.replace(manifest_path)
    return manifest



def _cellular_filter_sets(config: dict, enrichment: pd.DataFrame, cc_genes: set[str]) -> dict:
    """Display-only subsets from existing DE/enrichment outputs; no analysis or retrieval."""
    all_genes = {str(gene).strip() for gene in cc_genes if str(gene).strip()}
    modes = {"all": {"label": "All genes with Cellular Component annotations", "genes": sorted(all_genes),
                     "source_gene_count": len(all_genes), "term_count": 0, "available": True}}
    padj_cutoff = float(config.get("padj_cutoff", .05))
    lfc_cutoff = float(config.get("lfc_cutoff", 1))
    term_cutoff = float(config.get("term_padj_cutoff", padj_cutoff))
    de_genes: set[str] = set()
    de_error = ""
    try:
        path = str(config.get("result_file", "") or "")
        if not path or not Path(path).is_file():
            raise ValueError("Existing differential expression result file is unavailable")
        de = _read_flexible_table(path)
        gene_col = first_existing(de, [config.get("result_gene_column", "gene_id"), "gene_id", "GeneID", "gene", "locus_tag"])
        padj_col = first_existing(de, [config.get("padj_column", "padj"), "padj", "p.adjust", "FDR"])
        lfc_col = first_existing(de, [config.get("lfc_column", "log2FoldChange"), "log2FoldChange", "logFC"])
        if not all((gene_col, padj_col, lfc_col)):
            raise ValueError("differential expression gene, adjusted-p or fold-change column is unavailable")
        selected = pd.to_numeric(de[padj_col], errors="coerce").le(padj_cutoff) & pd.to_numeric(de[lfc_col], errors="coerce").abs().ge(lfc_cutoff)
        de_genes = set(de.loc[selected, gene_col].dropna().astype(str).str.strip())
    except (OSError, ValueError, KeyError) as error:
        de_error = str(error)
    modes["de"] = {"label": "Significant differentially expressed genes", "genes": sorted(de_genes & all_genes),
                   "source_gene_count": len(de_genes), "term_count": 0,
                   "available": not de_error, "error": de_error}
    ontology = first_existing(enrichment, ["ontology", "Ontology", "Category", "category"])
    padj = first_existing(enrichment, ["p.adjust", "padj", "FDR", "qvalue"])
    members = first_existing(enrichment, ["geneID", "genes", "gene_ids", "Genes"])
    term_id = first_existing(enrichment, ["ID", "GO_ID", "term_id"])
    usable = bool(ontology and padj and members)
    significant = enrichment.loc[pd.to_numeric(enrichment[padj], errors="coerce").le(term_cutoff)] if usable else pd.DataFrame()
    union: set[str] = set()
    total_terms = 0
    for branch in ("BP", "MF", "CC"):
        selected = significant.loc[significant[ontology].astype(str).str.upper().eq(branch)] if usable else pd.DataFrame()
        genes = {gene for value in selected[members] for gene in _split_gene_values(value)} if usable else set()
        count = int(selected[term_id].nunique()) if usable and term_id else len(selected)
        union.update(genes)
        total_terms += count
        modes[branch.lower()] = {"label": "Genes in significant " + {"BP": "Biological Process", "MF": "Molecular Function", "CC": "Cellular Component"}[branch] + " terms",
            "genes": sorted(genes & all_genes), "source_gene_count": len(genes), "term_count": count,
            "available": usable, "error": "" if usable else "Existing Gene Ontology enrichment membership is unavailable"}
    modes["go"] = {"label": "Genes in any significant Gene Ontology term", "genes": sorted(union & all_genes),
                   "source_gene_count": len(union), "term_count": total_terms, "available": usable,
                   "error": "" if usable else "Existing Gene Ontology enrichment membership is unavailable"}
    for mode in modes.values():
        mode["cc_gene_count"] = len(mode["genes"])
    return modes

def _go_cellular_component_schematic(nodes: pd.DataFrame, edges: pd.DataFrame, mapping: pd.DataFrame, output_dir: Path,
                                      *, config: dict | None = None, enrichment_result: pd.DataFrame | None = None) -> list[str]:
    # Only the shared database cache needs a single writer across comparisons.
    configured = str((config or {}).get("swissbiopics_cache_dir", "") or os.environ.get("BRA_DATABASE_LIBRARY", "")).strip()
    cache = Path(configured) / "SwissBioPics" if configured else Path(__file__).resolve().parents[1] / "Assets" / "SwissBioPics"
    lease = None
    if os.name == "posix":
        import fcntl
        try:
            cache.mkdir(parents=True, exist_ok=True)
            lease = (cache / ".plot-cache.lock").open("a")
        except OSError:
            pass  # A read-only library cannot have competing writers.
    try:
        if lease is not None:
            fcntl.flock(lease, fcntl.LOCK_EX)
        return _go_cellular_component_schematic_unlocked(nodes, edges, mapping, output_dir,
                                                         config=config, enrichment_result=enrichment_result)
    finally:
        if lease is not None:
            lease.close()


def _go_cellular_component_schematic_unlocked(nodes: pd.DataFrame, edges: pd.DataFrame, mapping: pd.DataFrame, output_dir: Path,
                                      *, config: dict | None = None, enrichment_result: pd.DataFrame | None = None) -> list[str]:
    """Render CC results with the official SwissBioPics component and cached SVG fallback."""
    del edges  # morphology and GO→location mapping belong to SwissBioPics, not local coordinates
    config = config or {}
    branch_by_term = dict(zip(nodes["GO_ID"].astype(str), nodes["ontology"].astype(str)))
    cc_map = mapping.loc[mapping["term_id"].map(branch_by_term).eq("CC")].drop_duplicates(["gene_id", "term_id"])
    if cc_map.empty:
        return []
    product_col = first_existing(cc_map, ["gene_function", "product", "protein_name", "function", "description", "annotation"])
    protein_col = first_existing(cc_map, ["protein_accession", "protein_id", "accession"])
    gene_annotations = {}
    for _, mapped in cc_map.iterrows():
        gene = str(mapped["gene_id"])
        product = str(mapped[product_col]).strip() if product_col and pd.notna(mapped[product_col]) else ""
        protein = str(mapped[protein_col]).strip() if protein_col and pd.notna(mapped[protein_col]) else ""
        if product or protein:
            gene_annotations[gene] = {"product": product, "function": product, "protein": protein}
    go_ids = sorted(set(cc_map["term_id"].astype(str)))
    result = enrichment_result if enrichment_result is not None else pd.DataFrame()
    result_id = first_existing(result, ["ID", "term_id", "GO_ID"]) if not result.empty else None
    result_padj = first_existing(result, ["p.adjust", "padj", "FDR", "qvalue"]) if not result.empty else None
    result_rich = first_existing(result, ["RichFactor", "rich_factor", "GeneRatioNumeric"]) if not result.empty else None
    result_lookup = {str(row[result_id]): row for _, row in result.iterrows()} if result_id else {}

    taxid = ""
    for key in ("annotation_taxid", "taxonomy_id", "integrated_string_taxid", "annotation_organism"):
        raw = str(config.get(key, "") or "")
        match = re.search(r"(?:taxid\s*:\s*)?(\d+)", raw, re.I)
        if match:
            taxid = match.group(1)
            break
    gos = ",".join(go_ids)
    api_url = f"https://www.swissbiopics.org/api/{taxid}/go/{gos}" if taxid else ""
    cache_key = hashlib.sha256(f"{taxid}\n{gos}".encode("utf-8")).hexdigest()[:20]
    configured_cache = str(config.get("swissbiopics_cache_dir", "") or os.environ.get("BRA_DATABASE_LIBRARY", "")).strip()
    packaged_cache = Path(__file__).resolve().parents[1] / "Assets" / "SwissBioPics"
    cache_root = (Path(configured_cache) / "SwissBioPics") if configured_cache else packaged_cache
    cache_file = cache_root / f"tax{taxid or 'unknown'}_{cache_key}.html"
    offline = str(config.get("swissbiopics_offline", "")).strip().lower() in {"1", "true", "yes", "on"}
    library_manifest: dict = {}
    try:
        library_manifest = sync_swissbiopics_library(
            cache_root,
            catalogue_url=str(config.get("swissbiopics_catalogue_url") or SWISSBIOPICS_CATALOGUE_URL),
            offline=offline,
        )
    except Exception as exc:
        print(f"WARNING: SwissBioPics library update unavailable; continuing with local/request cache. {exc}", file=sys.stderr)
        manifest_path = cache_root / "library_manifest.json"
        if manifest_path.is_file():
            try:
                library_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, json.JSONDecodeError):
                library_manifest = {}
    display_snapshot = ""
    mapping_snapshot = ""
    display_source_url = api_url
    mapping_source_url = api_url
    mapping_requested_go: set[str] = set()
    organism_name = str(config.get("annotation_organism") or config.get("organism") or "")
    morphology_hint = " ".join(str(config.get(key) or "") for key in ("swissbiopics_morphology", "organism_morphology", "gram_class", "membrane_class"))
    local_asset = _resolve_swissbiopics_asset(
        library_manifest, cache_root, taxid, go_ids,
        organism=organism_name, morphology_hint=morphology_hint,
    )
    if local_asset:
        try:
            display_snapshot = Path(local_asset["resolved_path"]).read_text(encoding="utf-8")
            display_source_url = str(local_asset.get("source_url") or api_url)
        except (OSError, UnicodeError):
            display_snapshot = ""
    mapping_asset = _resolve_swissbiopics_mapping_snapshot(library_manifest, cache_root, taxid, go_ids)
    if mapping_asset:
        try:
            mapping_snapshot = Path(mapping_asset["resolved_path"]).read_text(encoding="utf-8")
            mapping_source_url = str(mapping_asset.get("source_url") or api_url)
            mapping_requested_go = set(map(str, mapping_asset.get("go_ids", [])))
        except (OSError, UnicodeError) as exc:
            print(f"WARNING: SwissBioPics resolved mapping cache unreadable; continuing with another fallback. {exc}", file=sys.stderr)
            mapping_snapshot = ""
            mapping_requested_go = set()
    # Compatibility with pre-manifest exact-request caches.  The filename is
    # derived from the complete requested GO list, so it is a complete mapping
    # request even when some terms are absent from the returned morphology.
    if not mapping_snapshot and cache_file.is_file():
        try:
            mapping_snapshot = cache_file.read_text(encoding="utf-8")
            mapping_requested_go = set(go_ids)
        except (OSError, UnicodeError) as exc:
            print(f"WARNING: SwissBioPics mapping cache unreadable; continuing with another fallback. {exc}", file=sys.stderr)
    cache_status = "local_library" if local_asset and display_snapshot else "cached" if mapping_snapshot else "not_cached"
    if api_url and not offline and not set(go_ids).issubset(mapping_requested_go):
        try:
            request = urllib.request.Request(api_url, headers={"User-Agent": "BacterialRNAAnalysis/SwissBioPics-0.0.29"})
            with urllib.request.urlopen(request, timeout=25) as response:
                candidate = response.read(16 * 1024 * 1024 + 1).decode("utf-8")
            if len(candidate.encode("utf-8")) > 16 * 1024 * 1024 or "<svg" not in candidate or "subcellular_location" not in candidate:
                raise ValueError("SwissBioPics returned an invalid or oversized SVG response")
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            temporary = cache_file.with_suffix(".tmp")
            temporary.write_text(candidate, encoding="utf-8")
            temporary.replace(cache_file)
            mapping_snapshot, mapping_requested_go, cache_status = candidate, set(go_ids), "downloaded"
            mapping_source_url = api_url
            resolved_id = (re.search(r"<svg\b[^>]*\bid=[\"']([^\"']+)", mapping_snapshot, re.I) or [None, f"tax{taxid}-{cache_key}"])[1]
            library_manifest = _register_swissbiopics_snapshot(
                cache_root, mapping_snapshot, image_id=str(resolved_id), taxid=taxid,
                go_ids=go_ids, source_url=api_url,
            )
        except Exception as exc:
            print(f"WARNING: SwissBioPics resolution unavailable; the report will use its cache or labelled legacy fallback. {exc}", file=sys.stderr)

    if not mapping_snapshot:
        mapping_snapshot = display_snapshot
        mapping_source_url = display_source_url
    if not display_snapshot:
        display_snapshot = mapping_snapshot
        display_source_url = mapping_source_url
    # Packaged morphology SVGs retain all native structures, but API snapshot
    # visibility may hide structures unrelated to the request that created the
    # asset. Reveal those groups only in the display copy; mapping remains tied
    # to the untouched taxid/multi-GO snapshot above.
    display_snapshot = _prepare_full_swissbiopics_display(display_snapshot)

    technical = output_dir / "Intermediate files" / "SwissBioPics"
    technical.mkdir(parents=True, exist_ok=True)
    display_snapshot_sha = hashlib.sha256(display_snapshot.encode("utf-8")).hexdigest() if display_snapshot else ""
    mapping_snapshot_sha = hashlib.sha256(mapping_snapshot.encode("utf-8")).hexdigest() if mapping_snapshot else ""
    if display_snapshot:
        snapshot_path = technical / f"tax{taxid}_{cache_key}.html"
        snapshot_path.write_text(display_snapshot, encoding="utf-8")
        (technical / f"tax{taxid}_{cache_key}_display.svg").write_text(display_snapshot, encoding="utf-8")
    if mapping_snapshot:
        (technical / f"tax{taxid}_{cache_key}_mapping.svg").write_text(mapping_snapshot, encoding="utf-8")
    image_match = re.search(r"<svg\b[^>]*\bid=[\"']([^\"']+)", display_snapshot, re.I)
    image_id = image_match.group(1) if image_match else ""
    represented = _swissbiopics_go_to_sl(mapping_snapshot, go_ids)

    rows = []
    padj_cutoff = float(config.get("term_padj_cutoff", config.get("padj_cutoff", .05)) or .05)
    for go_id in go_ids:
        genes = sorted(set(cc_map.loc[cc_map["term_id"].astype(str).eq(go_id), "gene_id"].astype(str)))
        source_row = result_lookup.get(go_id)
        padj = pd.to_numeric(pd.Series([source_row.get(result_padj) if source_row is not None and result_padj else np.nan]), errors="coerce").iloc[0]
        rich = pd.to_numeric(pd.Series([source_row.get(result_rich) if source_row is not None and result_rich else np.nan]), errors="coerce").iloc[0]
        # Keep the HTML payload JSON-safe when no official snapshot is available.
        present = go_id in represented if mapping_snapshot else None
        rows.append({"go_id": go_id, "GO_ID": go_id, "swissbiopics_sl_id": represented.get(go_id, ""),
                     "term_name": str(nodes.loc[nodes["GO_ID"].astype(str).eq(go_id), "term"].iloc[0]) if "term" in nodes.columns and nodes["GO_ID"].astype(str).eq(go_id).any() else go_id,
                     "swissbiopics_present": present, "swissbiopics_image_id": image_id,
                     "mapping_status": "represented" if present is True else "not_represented" if present is False else "pending_online_resolution",
                     "gene_count": len(genes), "mapped_genes": "/".join(genes), "genes": "/".join(genes),
                     "adjusted_p": padj, "rich_factor": rich,
                     "significant": bool(pd.notna(padj) and float(padj) <= padj_cutoff),
                     "taxid": taxid, "source_url": mapping_source_url, "cache_status": cache_status,
                     "snapshot_sha256": mapping_snapshot_sha})
    summary = pd.DataFrame(rows)
    summary.to_csv(output_dir / "go_cellular_component_summary.tsv", sep="\t", index=False)
    selected_morphology = str((local_asset or {}).get("morphology") or (local_asset or {}).get("name") or "")
    selected_page_id = str((local_asset or {}).get("page_id") or image_id)
    provenance = {"component": "@swissprot/swissbiopics-visualizer", "version": "0.0.29", "taxid": taxid,
                  "gos": go_ids, "selected_image_id": image_id,
                  "selected_catalogue_image_id": str((local_asset or {}).get("image_id") or image_id),
                  "source_url": display_source_url, "mapping_source_url": mapping_source_url,
                  "selected_page_id": selected_page_id, "selected_morphology": selected_morphology,
                  "selected_gram_class": str((local_asset or {}).get("gram_class") or ""),
                  "selected_membrane_class": str((local_asset or {}).get("membrane_class") or ""),
                  "retrieved_or_used_utc": datetime.now(timezone.utc).isoformat(), "cache_status": cache_status,
                  "snapshot_sha256": display_snapshot_sha, "mapping_snapshot_sha256": mapping_snapshot_sha,
                  "mapping_requested_go_count": len(set(go_ids) & mapping_requested_go),
                  "mapping_resolved_go_count": len(represented),
                  "package_license": "ISC", "image_license": "CC BY 4.0",
                  "doi": "10.1093/database/baac026",
                  "library_available": int(library_manifest.get("available_count", 0)),
                  "library_catalogue_count": int(library_manifest.get("catalogue_count", 0))}
    (technical / "provenance.json").write_text(json.dumps(provenance, indent=2, ensure_ascii=False), encoding="utf-8")

    asset_root = Path(__file__).resolve().parents[3] / "App" / "assets"
    legacy = asset_root / "bacterial_cell_component_base.png"
    legacy_uri = ""
    try:
        if legacy.is_file():
            legacy_uri = "data:image/png;base64," + base64.b64encode(legacy.read_bytes()).decode("ascii")
    except OSError as exc:
        print(f"WARNING: Labelled legacy cellular-component image unavailable. {exc}", file=sys.stderr)
    payload = _strict_json_dumps(rows)
    svg_match = re.search(r"<svg\b[\s\S]*?</svg>", display_snapshot, re.I)
    official_svg = svg_match.group(0) if svg_match else ""
    official_svg = re.sub(r"<script\b[\s\S]*?</script>", "", official_svg, flags=re.I)
    official_svg = re.sub(r"\s+on[a-z]+\s*=\s*([\"']).*?\1", "", official_svg, flags=re.I | re.S)
    official_svg = re.sub(r"\s+(?:href|xlink:href)\s*=\s*([\"'])https?://.*?\1", "", official_svg, flags=re.I | re.S)
    visual = official_svg or (f'<p class="cache-warning">No official local morphology matched this taxonomy ID. The image below is a labelled legacy reference.</p><img class="legacy" src="{legacy_uri}" alt="Legacy bacterial cellular-component reference">' if legacy_uri else '<p class="cache-warning">No official local morphology matched this taxonomy ID and the labelled legacy image is unavailable. The mapped cellular-component table remains available in the linked spreadsheet.</p>')
    locations: dict[str, list[dict]] = {}
    for row in rows:
        if row["swissbiopics_sl_id"]:
            locations.setdefault(row["swissbiopics_sl_id"], []).append(row)
    native_components = _swissbiopics_native_components(display_snapshot)
    if not native_components and local_asset:
        native_components = list(local_asset.get("native_components", []))
    component_records: list[dict] = []
    for component in native_components:
        sl_id = str(component.get("sl_id", ""))
        mapped_rows = locations.get(sl_id, [])
        genes = sorted(set(gene for row in mapped_rows for gene in row["mapped_genes"].split("/") if gene))
        component_records.append({
            "sl_id": sl_id, "name": str(component.get("name") or sl_id),
            "parent_sl_id": str(component.get("parent_sl_id") or ""),
            "depth": int(component.get("depth") or 0),
            "document_order": int(component.get("document_order") or len(component_records)),
            "genes": genes, "go_ids": sorted(set(row["go_id"] for row in mapped_rows)),
            "significant": any(bool(row.get("significant")) for row in mapped_rows),
        })
    all_cc_genes = set(cc_map["gene_id"].astype(str))
    represented_genes = set(gene for component in component_records for gene in component["genes"])
    unmatched_genes = sorted(all_cc_genes - represented_genes)
    if unmatched_genes:
        unmatched_go_ids = sorted(set(cc_map.loc[cc_map["gene_id"].astype(str).isin(unmatched_genes), "term_id"].astype(str)))
        component_records.append({
            "sl_id": "__unrepresented__",
            "name": "Genes not represented on this morphology",
            "parent_sl_id": "",
            "depth": 0,
            "document_order": len(component_records),
            "genes": unmatched_genes,
            "go_ids": unmatched_go_ids,
            "significant": False,
            "pseudo": True,
        })
    location_html = "".join(
        f'<button type="button" data-sl="{html.escape(component["sl_id"])}" style="--depth:{int(component.get("depth", 0))}"><b>{html.escape(component["name"])} ({len(component["genes"])} genes)</b></button>'
        for component in component_records
    ) or '<p class="muted">No native SwissBioPics structures were found in this morphology.</p>'
    initial_status = ""
    annotations_payload = _strict_json_dumps(gene_annotations)
    filters_payload = _strict_json_dumps(_cellular_filter_sets(config, result, all_cc_genes))
    components_payload = _strict_json_dumps(component_records)
    document = r'''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>SwissBioPics cellular components</title>
<style>html,body{width:100%;height:100%;min-height:0}body{box-sizing:border-box;margin:0;height:100vh;min-height:0;overflow:hidden;padding:6px 8px 2px;display:flex;flex-direction:column;font:14px/1.42 "Segoe UI",Arial,sans-serif;color:#173426;background:#fff}.status,.muted{margin:2px 0 4px;color:#516459}.status:empty{display:none}.layout{display:grid;grid-template-columns:minmax(0,1fr) minmax(170px,205px);gap:7px;align-items:stretch;min-height:0;overflow:hidden;flex:1 1 auto}.official-svg{min-width:0;min-height:0;width:100%;height:100%;display:flex;align-items:center;justify-content:center;overflow:hidden}.official-svg svg{display:block;width:100%;height:100%;max-width:100%;max-height:100%}.locations{display:flex;flex-direction:column;gap:0;width:100%;min-height:0;overflow:hidden;font-size:9.75px;line-height:1.08;box-sizing:border-box;padding:14px 0 1px}.locations button{text-align:left;padding:1px 2px 1px calc(2px + var(--depth,0)*10px);border:0;border-radius:2px;background:transparent;color:#173426;cursor:pointer;font:inherit}.locations button b{font-weight:500}.locations button:hover,.locations button.bra-hover,.locations button.bra-locked{background:#e3f0e7;box-shadow:inset 2px 0 #4f8c68}.attribution{display:flex;align-items:center;gap:5px;flex:0 0 auto;margin:2px 0 0;padding:0;color:#516459;font-size:8px;line-height:1.05}.swiss-logo-slot{display:inline-flex;align-items:center;flex:0 0 auto;min-width:0}.swiss-logo-slot:empty{display:none}.swiss-logo-slot svg{display:block;width:auto;height:20px;max-width:118px}.attribution-text{min-width:0}.legacy{display:block;max-width:100%;max-height:100%;margin:auto}.cache-warning{padding:10px;border:1px solid #d3a64b;background:#fff8df}.bra-interactive{cursor:pointer}.bra-fill-significant{fill:#d1495b!important;fill-opacity:.82}.bra-fill-mapped{fill:#4f9b62!important;fill-opacity:.82}.bra-stroke-significant{stroke:#d1495b!important}.bra-stroke-mapped{stroke:#4f9b62!important}.bra-cellular-theme{stroke:#4f9b62!important;stroke-width:1px!important}.bra-filter-mapped{stroke:#347a48!important;stroke-width:1.8px!important}.bra-filter-significant{stroke:#347a48!important;stroke-width:1.8px!important}.bra-locked{stroke:#7b2cbf!important;stroke-width:4px!important}.bra-hover{stroke:#d88600!important;stroke-width:3px!important}@media(max-width:760px){.layout{grid-template-columns:minmax(0,1fr) minmax(132px,160px);gap:4px}.locations{font-size:8.5px;padding-top:8px}.official-svg{min-height:0}}</style></head><body>
<p class="status" id="status">__INITIAL_STATUS__</p><main class="layout"><div id="officialSvg" class="official-svg">__VISUAL__</div><aside id="locationList" class="locations" aria-label="Mapped cellular locations">__LOCATIONS__</aside></main>
<footer class="attribution"><span id="swissLogoSlot" class="swiss-logo-slot"></span><span class="attribution-text">SwissBioPics, SIB Swiss Institute of Bioinformatics · CC BY 4.0 · <a href="https://doi.org/10.1093/database/baac026">SwissBioPics publication</a>. Local cache integration · visualizer package metadata 0.0.29 / ISC.</span></footer>
<script id="braCellularFilters" type="application/json">__FILTERS__</script><script id="braData" type="application/json">__DATA__</script><script id="braComponents" type="application/json">__COMPONENTS__</script><script id="braGeneAnnotations" type="application/json">__ANNOTATIONS__</script><script>(()=>{const root=document.getElementById('officialSvg'),status=document.getElementById('status'),initialStatus=status?.textContent||'',rows=JSON.parse(document.getElementById('braData').textContent),components=JSON.parse(document.getElementById('braComponents').textContent),geneAnnotations=JSON.parse(document.getElementById('braGeneAnnotations').textContent),byGo=new Map(rows.map(r=>[r.go_id,r])),bySl=new Map(components.map(component=>[component.sl_id,component]));
const filterSets=JSON.parse(document.getElementById('braCellularFilters').textContent);let activeMode='all',activeGeneSet=new Set(filterSets.all.genes),filterStatus=initialStatus;
const componentGenes=component=>(component.genes||[]).filter(gene=>activeGeneSet.has(String(gene)));
function applyCellularFilter(mode){
  activeMode=filterSets[mode]?mode:'all';const entry=filterSets[activeMode];activeGeneSet=new Set(entry.genes);lockComponents([]);clearClass('bra-hover');
  ['bra-fill-mapped','bra-stroke-mapped','bra-fill-significant','bra-stroke-significant','bra-filter-mapped','bra-filter-significant'].forEach(clearClass);
  components.forEach(component=>{const genes=componentGenes(component);document.querySelectorAll(`[data-sl="${CSS.escape(component.sl_id)}"] b`).forEach(item=>{item.textContent=`${component.name} (${genes.length} genes)`;});
    if(genes.length)passivePrimitivesForComponent(component).forEach(item=>item.classList.add(component.significant?'bra-filter-significant':'bra-filter-mapped'));
  });
  filterStatus=`${entry.label} · ${entry.term_count?entry.term_count+' significant terms · ':''}${entry.source_gene_count} source genes · ${entry.cc_gene_count} with Cellular Component annotation${entry.error?' · '+entry.error:''}`;if(status)status.textContent=filterStatus;
  if(parent&&parent!==window)parent.postMessage({type:'bra-cellular-filter-state',mode:activeMode,genes:[...activeGeneSet],summary:entry,catalog:Object.fromEntries(Object.entries(filterSets).map(([key,value])=>[key,{label:value.label,available:value.available,error:value.error}]))},'*');
}
const goClass=id=>'GO'+String(Number(String(id).replace(/^GO:/,''))),graphicSelector='path,rect,circle,ellipse,polygon,polyline,line,use';
const targetsFor=row=>{const cls=goClass(row.go_id);return [...root.querySelectorAll('.'+cls+',.mp_'+cls+',.part_'+cls)];};
function ownedPrimitives(target){const owner=target.matches?.('g.subcellular_location')?target:target.closest?.('g.subcellular_location'),candidates=target.matches?.(graphicSelector)?[target]:[...(target.querySelectorAll?.(graphicSelector)||[])];return owner?candidates.filter(item=>item.closest?.('g.subcellular_location')===owner):candidates;}
function primitivesFor(row){return [...new Set(targetsFor(row).flatMap(ownedPrimitives))];}
function paint(row){for(const target of targetsFor(row)){target.classList.add('bra-interactive');const values=new Set(String(target.dataset.braGo||'').split(',').filter(Boolean));values.add(row.go_id);target.dataset.braGo=[...values].join(',');for(const item of ownedPrimitives(target)){const computed=getComputedStyle(item),strokeOnly=['line','polyline'].includes(item.localName)||computed.fill==='none'||computed.fill==='rgba(0, 0, 0, 0)';item.classList.add(strokeOnly?(row.significant?'bra-stroke-significant':'bra-stroke-mapped'):(row.significant?'bra-fill-significant':'bra-fill-mapped'));}}}
function clearClass(name){root.querySelectorAll?.('.'+name).forEach(item=>item.classList.remove(name));document.querySelectorAll('.locations .'+name).forEach(item=>item.classList.remove(name));}
function groupFor(component){return component?root.querySelector(`g.subcellular_location#${CSS.escape(component.sl_id)}`):null;}
function primitivesForComponent(component){const group=groupFor(component);if(!group)return [];const owned=ownedPrimitives(group);if(owned.length)return owned;return [...new Set([...group.querySelectorAll('g.subcellular_location')].flatMap(ownedPrimitives))];}
function passivePrimitivesForComponent(component){const group=groupFor(component);if(!group)return [];/* Composite parents communicate membership in the list, not through whole-cell outlines. */if(group.querySelector('g.subcellular_location'))return [];return ownedPrimitives(group).filter(item=>{if(/background|canvas|whole.cell/i.test(String(item.id||'')))return false;const svg=root.querySelector('svg');try{const box=item.getBBox(),bounds=svg?.viewBox?.baseVal;if(bounds?.width>0&&bounds?.height>0&&box.width*box.height>bounds.width*bounds.height*.65)return false;}catch(_err){return false;}return true;});}
function applyCellularTheme(){components.filter(component=>component.sl_id!=='__unrepresented__').forEach(component=>passivePrimitivesForComponent(component).forEach(item=>item.classList.add('bra-cellular-theme')));}
function rowsForComponent(component){const wanted=new Set(component?.go_ids||[]);return rows.filter(row=>wanted.has(row.go_id));}
function setComponentClass(component,name,on=true){primitivesForComponent(component).forEach(item=>item.classList.toggle(name,on));document.querySelectorAll(`[data-sl="${CSS.escape(component.sl_id)}"]`).forEach(item=>item.classList.toggle(name,on));}
function lockComponents(selected){clearClass('bra-locked');selected.forEach(component=>setComponentClass(component,'bra-locked'));}
function clearCellularSelection(notify=true){lockComponents([]);if(status)status.textContent=filterStatus;if(notify&&parent&&parent!==window)parent.postMessage({type:'bra-specialized-clear-selection'},'*');}
const sendComponents=selected=>{if(!selected.length)return;const relatedRows=selected.flatMap(rowsForComponent),genes=[...new Set(selected.flatMap(componentGenes))],first=selected[0],label=selected.length===1?first.name:`${first.name} and ${selected.length-1} related structures`,message={type:'bra-specialized-selection',term_id:first.sl_id,term_ids:selected.map(component=>component.sl_id),label,genes,annotations:Object.fromEntries(genes.filter(gene=>geneAnnotations[gene]).map(gene=>[gene,geneAnnotations[gene]])),context:[first.sl_id,first.name,relatedRows.map(row=>row.go_id)]};if(status)status.textContent=`${label} · ${genes.length} mapped gene${genes.length===1?'':'s'}.`;if(parent&&parent!==window)parent.postMessage(message,'*');};
function moveSwissLogosToAttribution(){const logos=root.querySelector('#logos'),slot=document.getElementById('swissLogoSlot');if(!logos||!slot)return false;let bbox;try{bbox=logos.getBBox();}catch(_err){return false;}if(!bbox||![bbox.x,bbox.y,bbox.width,bbox.height].every(Number.isFinite)||bbox.width<=0||bbox.height<=0)return false;const miniSvg=document.createElementNS('http://www.w3.org/2000/svg','svg'),padding=2;miniSvg.setAttribute('viewBox',`${bbox.x-padding} ${bbox.y-padding} ${bbox.width+padding*2} ${bbox.height+padding*2}`);miniSvg.setAttribute('aria-label','SwissBioPics and SIB logos');miniSvg.setAttribute('role','img');logos.removeAttribute('transform');miniSvg.appendChild(logos);slot.replaceChildren(miniSvg);return true;}
function bind(){const svg=root.querySelector('svg');if(!svg)return;moveSwissLogosToAttribution();components.forEach(component=>{const group=groupFor(component);if(!group)return;group.classList.add('bra-interactive');group.addEventListener('pointerenter',()=>setComponentClass(component,'bra-hover'));group.addEventListener('pointerleave',()=>clearClass('bra-hover'));group.addEventListener('click',event=>{event.preventDefault();event.stopPropagation();lockComponents([component]);sendComponents([component]);});});document.addEventListener('click',event=>{if(event.target.closest?.('g.subcellular_location,[data-sl],.bra-interactive,a,button,input,select'))return;clearCellularSelection();});}
document.querySelectorAll('[data-sl]').forEach(button=>{const component=bySl.get(button.dataset.sl);if(!component)return;button.addEventListener('pointerenter',()=>setComponentClass(component,'bra-hover'));button.addEventListener('pointerleave',()=>clearClass('bra-hover'));button.addEventListener('click',()=>{lockComponents([component]);sendComponents([component]);});});
function focusGenes(genes){const wanted=new Set((genes||[]).map(String)),selected=components.filter(component=>componentGenes(component).some(gene=>wanted.has(String(gene))));lockComponents(selected);}
function focusTerms(terms){const wanted=new Set((terms||[]).map(value=>String(value).toLowerCase())),selected=components.filter(component=>wanted.has(String(component.sl_id).toLowerCase())||wanted.has(String(component.name).toLowerCase())||(component.go_ids||[]).some(id=>wanted.has(String(id).toLowerCase())));lockComponents(selected);}
bind();window.addEventListener('message',event=>{const data=event.data||{};if(data.type==='bra-cellular-filter')applyCellularFilter(data.mode);else if(data.type==='bra-highlight-gene')focusGenes([data.gene]);else if(data.type==='bra-highlight-genes')focusGenes(data.genes||[]);else if(data.type==='bra-highlight-term')focusTerms(data.terms?.length?data.terms:[data.term]);else if(data.type==='bra-highlight-category')focusTerms(data.categories?.length?data.categories:[data.category]);else if(data.type==='bra-specialized-command'&&data.command==='clearSelection')clearCellularSelection(false);});if(parent&&parent!==window)parent.postMessage({type:'bra-specialized-ready',capabilities:{selectionInfo:true,labels:false,gridlines:false,axisTitles:false,gradientPalette:false,primaryColorVisible:false,secondaryColorVisible:false,networkColorsVisible:false,exportFormats:['html']}},'*');applyCellularTheme();applyCellularFilter('all');})();</script></body></html>'''
    replacements = {"__INITIAL_STATUS__": html.escape(initial_status), "__VISUAL__": visual,
                    "__LOCATIONS__": location_html, "__DATA__": payload,
                    "__COMPONENTS__": components_payload,
                    "__ANNOTATIONS__": annotations_payload, "__FILTERS__": filters_payload}
    for key, value in replacements.items():
        document = document.replace(key, value)
    (output_dir / "go_cellular_component_interactive.html").write_text(document, encoding="utf-8")
    return ["go_cellular_component_interactive.html"]


def write_go_binary_cut_page(output_dir: Path, status: dict, clusters: pd.DataFrame,
                             keywords: pd.DataFrame, gene_to_go: pd.DataFrame | None = None,
                             view: str = "clusters") -> Path:
    """Display cached native clusters; absent membership is unknown, never zero."""
    rows = clusters.fillna("").to_dict("records")
    members: dict[str, list[str]] = {}
    if gene_to_go is not None and not gene_to_go.empty:
        gene_column = first_existing(gene_to_go, ["gene_id", "geneID", "gene"])
        go_column = first_existing(gene_to_go, ["go_id", "GO_ID", "term_id", "go_terms", "GO"])
        if gene_column and go_column:
            for _, record in gene_to_go.iterrows():
                for term in re.findall(r"GO:\d{7}", str(record[go_column])):
                    gene = str(record[gene_column]).strip()
                    if gene and gene.lower() != "nan":
                        members.setdefault(term, []).append(gene)
    for row in rows:
        row["metric"] = row.get("metric") or row.get("similarity_metric", "")
        genes = list(dict.fromkeys(re.split(r"[/;,|\s]+", str(row.get("geneID", "")).strip())))
        genes = [gene for gene in genes if gene]
        if not genes:
            genes = list(dict.fromkeys(members.get(str(row.get("term_id", "")), [])))
        row["genes"] = genes
        row["membership"] = f"{len(genes)} mapped genes" if genes else "Unavailable — term details only"
    branches = {}
    for branch, details in status.get("branches", {}).items():
        views = {}
        for native_view in ("clusters", "heatmap", "dendrogram"):
            native = details.get("views", {}).get(native_view, details if native_view == "clusters" else {})
            exports = {}
            for fmt in ("svg", "pdf", "png"):
                suffix = "" if native_view == "clusters" else f"_{native_view}"
                path = output_dir / "Figures" / "GO binary cut" / f"go_binary_cut_{branch}{suffix}.{fmt}"
                if native.get("status") == "complete" and path.is_file():
                    mime = {"svg": "image/svg+xml", "pdf": "application/pdf", "png": "image/png"}[fmt]
                    exports[fmt] = f"data:{mime};base64," + base64.b64encode(path.read_bytes()).decode()
            views[native_view] = {"exports": exports, "geometry": native.get("exports", {}).get("svg", {}).get("geometry")}
        branches[branch] = {**details, "views": views}
    summary = [f"{key}: {value.get('status', 'unavailable')} · {value.get('terms', 0)} eligible terms"
               for key, value in branches.items()]
    missing = status.get("missing_packages", [])
    if isinstance(missing, str):
        missing = [missing]
    if missing:
        summary.insert(0, "Missing optional packages: " + ", ".join(missing))
    if status.get("reason"):
        summary.insert(0, str(status["reason"]))
    renderer = Path(__file__).resolve().parents[1] / "R" / "go_binary_cut_plot.R"
    native_code = {"source": renderer.read_text(encoding="utf-8") if renderer.is_file() else "# Native R renderer source unavailable in this installation.",
                   "metric": status.get("metric", "Wang"), "seed": status.get("seed", 20261008),
                   "packageVersions": status.get("package_versions", {})}
    payload = json.dumps({"rows": rows, "branches": branches, "view": view, "unavailableReason": "; ".join(summary), "nativeCode": native_code}).replace("</", "<\\/")
    page = r'''<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>GO binary-cut companion</title>
<style>html,body{margin:0;height:100%;font:14px Arial;color:#174a3a}body{display:flex;flex-direction:column;overflow:hidden}header{padding:8px 12px;flex:none}h1{font-size:17px;margin:0 0 6px}.controls{display:flex;flex-wrap:wrap;gap:12px;align-items:center}select{max-width:100%;padding:5px}.workspace{min-height:0;flex:1;padding:0 10px 8px}.heatmap{height:100%;min-height:0}.heatmap img{width:100%;height:100%;object-fit:contain;cursor:crosshair}footer{flex:none;padding:5px 12px;font-size:12px}pre{white-space:pre-wrap;max-height:160px;overflow:auto}table{border-collapse:collapse;font-size:12px}td,th{padding:5px;border:1px solid #ccd8d0}tbody tr{cursor:pointer}.selected{background:#c9e8dc}.bra-embedded .standalone{display:none}details{margin:4px 0}#inspection{padding:4px 0;font-size:12px}#empty{padding:18px}#fallback{max-height:180px;overflow:auto}</style></head><body>
<header><div class="controls standalone"><label>Ontology <select id="ontology"></select></label><label id="keywordControl"><input type="checkbox" id="showKeywords" checked>Native word clouds</label><label>Export <select id="format"><option>svg</option><option>pdf</option><option>png</option></select></label><button id="export">Export</button></div><div id="inspection" role="status"></div></header>
<main class="workspace"><section class="heatmap"><img id="heatmap" alt="Static native simplifyEnrichment semantic heatmap"><div id="empty" hidden></div></section></main>
<footer class="standalone"><details><summary>Actual cluster assignments</summary><div id="fallback"></div></details></footer>
<script>const data=__DATA__,embedded=parent!==window;let branch=Object.keys(data.branches)[0]||'',showKeywords=true;
const $=id=>document.getElementById(id),esc=value=>String(value??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])),send=p=>{if(embedded)parent.postMessage(p,'*');},branchRows=()=>data.rows.filter(row=>row.ontology===branch);
if(embedded)document.body.classList.add('bra-embedded');
for(const name of Object.keys(data.branches)){const option=document.createElement('option');option.value=name;option.textContent=name+' · '+data.branches[name].terms+' terms';$('ontology').append(option);}
function showRows(rows,label){send({type:'bra-binary-cut-table',rows:rows.map(({genes,...row})=>row),label:label||branch+' · native cluster assignments'});}
const nativeView=()=>data.view==='dendrogram'?'dendrogram':showKeywords?'clusters':'heatmap',figure=()=>data.branches[branch]?.views?.[nativeView()]||{};
function sendNativeCode(requestId=0){
  const code=data.nativeCode||{},metric=String(code.metric||'Wang'),view=nativeView(),quote=JSON.stringify;
  const recipe=`# Cached visualization only; no enrichment, similarity scoring or binary_cut recalculation.
# Run from the Functional result directory. Save the Actual R renderer tab here as go_binary_cut_plot.R.
# Renderer: simplifyEnrichment / ComplexHeatmap; ontology ${branch}; view ${view}; metric ${metric}
# Package versions: ${JSON.stringify(code.packageVersions||{})}
source('go_binary_cut_plot.R')
cached <- read.delim('go_binary_cut_clusters.tsv', check.names = FALSE)
selected <- cached[cached$ontology == ${quote(branch)}, , drop = FALSE]
selected <- selected[order(selected$p.adjust, selected$term_id), , drop = FALSE]
stopifnot(nrow(selected) >= 2L, !anyDuplicated(selected$term_id), all(selected$similarity_metric == ${quote(metric)}))
scored <- read.delim(${quote('go_gosemsim_matrix_'+metric+'.tsv')}, check.names = FALSE)
mat <- as.matrix(scored[-1]); storage.mode(mat) <- 'double'; rownames(mat) <- scored[[1]]
mat <- mat[selected$term_id, selected$term_id, drop = FALSE]
stopifnot(all(is.finite(mat)), all(mat >= 0 & mat <= 1), max(abs(mat - t(mat))) <= 1e-8, all(abs(diag(mat) - 1) <= 1e-8))
set.seed(${Number.isSafeInteger(code.seed)?code.seed:20261008})
draw_binary_cut(mat, selected$cluster, data.frame(), ${quote(branch)},
  ${quote('go_binary_cut_'+branch+'_'+view+'.svg')}, 'svg',
  view = ${quote(view==='dendrogram'?'dendrogram':'clusters')}, draw_word_cloud = ${view==='clusters'?'TRUE':'FALSE'})
# Change only device/filename to 'pdf' or 'png' for the native export variants.
`;
  send({type:'bra-specialized-native-code',requestId,code:{rendererSource:'# Current native view: '+branch+' / '+view+' / '+metric+'\n'+String(code.source||'# Renderer source unavailable.'),recipe,ontology:branch,view,metric}});
}
if(data.view==='dendrogram'){document.title='GO semantic dendrogram heatmap';$('keywordControl').hidden=true;}
function inspect(ids){const rows=branchRows().filter(row=>ids.includes(row.term_id));$('inspection').textContent=rows.map(row=>row.term_id+' · '+row.Description+' · Cluster '+row.cluster+' · '+row.membership).join('; ');document.querySelectorAll('[data-term]').forEach(row=>row.classList.toggle('selected',ids.includes(row.dataset.term)));}
function choose(row){inspect([row.term_id]);if(row.genes.length)send({type:'bra-specialized-selection',term_id:row.term_id,label:row.Description,genes:row.genes,padj:row['p.adjust']});else showRows([row],row.term_id+' · membership unavailable');}
function render(publish=true){const details=data.branches[branch]||{},rows=branchRows(),native=figure(),reason=details.reason||data.unavailableReason;$('ontology').value=branch;$('showKeywords').checked=showKeywords;$('heatmap').hidden=!native.exports?.svg;$('heatmap').src=native.exports?.svg||'';$('empty').hidden=!!native.exports?.svg;$('empty').textContent=branch+' · '+(details.status||'unavailable')+' · '+(details.terms||0)+' eligible terms'+(reason?' — '+reason:'');$('inspection').textContent=branch+' · '+rows.length+' terms · '+(details.clusters??new Set(rows.map(row=>row.cluster)).size)+' cached clusters';
const columns=['term_id','Description','ontology','cluster','p.adjust','metric','membership'];$('fallback').innerHTML='<table><thead><tr>'+columns.map(c=>'<th>'+esc(c)+'</th>').join('')+'</tr></thead><tbody>'+rows.map(row=>'<tr data-term="'+esc(row.term_id)+'">'+columns.map(c=>'<td>'+esc(row[c])+'</td>').join('')+'</tr>').join('')+'</tbody></table>';$('fallback').querySelectorAll('[data-term]').forEach(tr=>tr.onclick=()=>choose(rows.find(row=>row.term_id===tr.dataset.term)));if(publish)showRows(rows);sendNativeCode();}
function exportFigure(fmt){const uri=figure().exports?.[fmt];if(!uri){$('inspection').textContent='No '+fmt.toUpperCase()+' native export for '+branch;return;}const a=document.createElement('a');a.href=uri;a.download='go_binary_cut_'+branch+(nativeView()==='clusters'?'':'_'+nativeView())+'.'+fmt;a.click();}
$('ontology').onchange=()=>{branch=$('ontology').value;render();};$('showKeywords').onchange=()=>{showKeywords=$('showKeywords').checked;render(false);};$('export').onclick=()=>exportFigure($('format').value);
$('heatmap').onclick=event=>{const geometry=figure().geometry,bounds=geometry?.bounds;if(!bounds||!Array.isArray(geometry.term_order))return;const rect=$('heatmap').getBoundingClientRect(),aspect=Number(geometry.aspect);if(!Number.isFinite(aspect)||aspect<=0||rect.width<=0||rect.height<=0)return;const width=Math.min(rect.width,rect.height*aspect),height=width/aspect,x=(event.clientX-rect.left-(rect.width-width)/2)/width,y=(event.clientY-rect.top-(rect.height-height)/2)/height;if(x<bounds.x||x>bounds.x+bounds.width||y<bounds.y||y>=bounds.y+bounds.height)return;const index=Math.floor((y-bounds.y)/bounds.height*geometry.term_order.length),row=branchRows().find(row=>row.term_id===geometry.term_order[index]);if(row)choose(row);};
window.addEventListener('message',event=>{if(event.source!==parent)return;const p=event.data||{};if(p.type==='bra-specialized-code-request'){if(Number.isSafeInteger(p.requestId)&&p.requestId>0)sendNativeCode(p.requestId);}else if(p.type==='bra-binary-cut-options'){const next=data.branches[p.ontology]?p.ontology:branch,changed=next!==branch;branch=next;showKeywords=p.showKeywords!==false;render(changed);}else if(p.type==='bra-highlight-term')inspect(p.terms||[p.term]);else if(p.type==='bra-specialized-command'){if(p.command==='clearSelection')inspect([]);if(p.command==='export')exportFigure(p.format||'svg');if(p.command==='reset')render(false);}});
send({type:'bra-specialized-ready',capabilities:{binaryCut:true,nativeRCode:true,nativeRenderer:'simplifyEnrichment/ComplexHeatmap',keywordControl:data.view!=='dendrogram',ontologyChoices:Object.keys(data.branches),ontology:branch,selectionInfo:false,labels:false,gridlines:false,axisTitles:false,axisSpacing:false,primaryColorVisible:false,secondaryColorVisible:false,tertiaryColorVisible:false,gradientPalette:false,exportFormats:['svg','pdf','png','html']}});render();</script></body></html>'''
    page = page.replace("__DATA__", payload)
    destination = output_dir / ("go_semantic_dendrogram_interactive.html" if view == "dendrogram" else "go_binary_cut_clusters_interactive.html")
    destination.write_text(page, encoding="utf-8")
    return destination


def go_binary_cut_companion(config: dict, output_dir: Path, result: pd.DataFrame | None = None,
                          nodes: pd.DataFrame | None = None, cache_dir: Path | None = None) -> list[str]:
    """Optional cached-only R visualization; missing packages never fail enrichment."""
    options = config.get("go_binary_cut", {})
    cache_dir = cache_dir or output_dir
    if not isinstance(options, dict) or str(options.get("enabled", False)).strip().lower() not in {"1", "true", "yes", "y", "on"}:
        return []
    assets = output_dir / "Figures" / "GO binary cut"
    assets.mkdir(parents=True, exist_ok=True)
    provenance_path = output_dir / "go_binary_cut_provenance.json"
    table_names = ("go_binary_cut_clusters.tsv", "go_binary_cut_cluster_keywords.tsv", "go_binary_cut_exclusions.tsv")
    # Resolve known compact exports, not unrelated projects or live annotation services.
    def cached_path(name: str) -> Path:
        candidates = [cache_dir / name]
        for folder in ("Functional annotation/GO semantic similarity", "Intermediate files/Provenance", "Intermediate files", "Intermediate files/Supporting files"):
            candidates.extend(cache_dir / folder / filename for filename in (name, name.replace("_", " ")))
        return next((path for path in candidates if path.is_file()), candidates[0])

    def cached_table(name: str, sheet: str) -> pd.DataFrame:
        path = cached_path(name)
        if path.is_file():
            return read_table(str(path))
        for name in ("Functional enrichment and co-expression results.xlsx", "GO analysis results.xlsx"):
            workbook = cache_dir / name
            if workbook.is_file():
                with pd.ExcelFile(workbook) as excel:
                    if sheet in excel.sheet_names:
                        return pd.read_excel(excel, sheet_name=sheet)
        return pd.DataFrame()

    status = {"engine": "simplifyEnrichment::binary_cut", "status": "unavailable", "branches": {}, "no_new_enrichment_or_similarity": True}
    helper = Path(__file__).resolve().parents[1] / "R" / "go_binary_cut_plot.R"
    helper_config = assets / "configuration.json"
    page_path = output_dir / "go_binary_cut_clusters_interactive.html"
    try:
        result = cached_table("enrichment_results.tsv", "Enrichment results") if result is None else result
        nodes = cached_table("go_ontology_nodes.tsv", "GO ontology nodes") if nodes is None else nodes
        metric = str(options.get("metric", "Wang"))
        if metric not in {"Wang", "Lin", "Rel", "Jiang"}:
            raise ValueError("Choose a verified normalized metric; raw Resnik is not eligible")
        inputs = {"result_file": assets / "enrichment_input.tsv", "nodes_file": assets / "ontology_input.tsv",
                  "matrix_file": cached_path(f"go_gosemsim_matrix_{metric}.tsv"),
                  "semantic_provenance_file": cached_path("go_semantic_provenance.json")}
        if result.empty or nodes.empty or not all(inputs[key].is_file() for key in ("matrix_file", "semantic_provenance_file")):
            raise ValueError("Cached real GO enrichment, ontology nodes and scored metric/provenance are required; no recomputation attempted")
        result.to_csv(inputs["result_file"], sep="\t", index=False)
        nodes.to_csv(inputs["nodes_file"], sep="\t", index=False)
        input_hashes = {key: hashlib.sha256(path.read_bytes()).hexdigest() for key, path in inputs.items()}
        renderer_hash = hashlib.sha256(helper.read_bytes()).hexdigest()
        if provenance_path.is_file() and helper_config.is_file() and page_path.is_file():
            prior, saved = load_config(str(provenance_path)), load_config(str(helper_config))
            exports = prior.get("output_sha256", {})
            if (prior.get("status") == "complete" and saved.get("options") == options
                    and prior.get("input_sha256") == input_hashes and prior.get("renderer_sha256") == renderer_hash
                    and all(branch.get("status") in {"complete", "too_few_terms"} for branch in prior.get("branches", {}).values())
                    and exports and all((output_dir / name).is_file()
                        and hashlib.sha256((output_dir / name).read_bytes()).hexdigest() == digest for name, digest in exports.items())):
                return [path.name for path in (page_path, output_dir / "go_semantic_dendrogram_interactive.html") if path.is_file()]
        runtime = shutil.which("Rscript")
        if not runtime:
            raise ValueError("Existing R runtime unavailable; install the optional compatible packages or use other plots")
        cached_assignments = {}
        prior_path = cached_path("go_binary_cut_provenance.json")
        prior_clusters = cached_path(table_names[0])
        prior_config = cache_dir / "Figures" / "GO binary cut" / "configuration.json"
        if prior_path.is_file() and prior_clusters.is_file() and prior_config.is_file():
            prior, saved = load_config(str(prior_path)), load_config(str(prior_config))
            cluster_digest = prior.get("output_sha256", {}).get(table_names[0])
            if (prior.get("engine") == "simplifyEnrichment::binary_cut" and prior.get("status") == "complete"
                    and prior.get("input_sha256") == input_hashes and saved.get("options") == options
                    and cluster_digest == hashlib.sha256(prior_clusters.read_bytes()).hexdigest()):
                snapshot = assets / "cached_assignments.tsv"
                snapshot.write_bytes(prior_clusters.read_bytes())
                cached_assignments["cached_clusters_file"] = str(snapshot.resolve())
        for name in table_names:
            pd.DataFrame(columns=["term_id", "ontology", "reason"]).to_csv(output_dir / name, sep="\t", index=False)
        helper_config.write_text(json.dumps({"output_dir": str(output_dir.resolve()), "options": options,
            **{key: str(path.resolve()) for key, path in inputs.items()}, **cached_assignments}, indent=2), encoding="utf-8")
        completed = subprocess.run([runtime, str(helper), str(helper_config)], capture_output=True, text=True, timeout=900)
        (assets / "visualization.log").write_text(completed.stdout + completed.stderr, encoding="utf-8")
        if provenance_path.is_file():
            status = load_config(str(provenance_path))
        status["input_sha256"] = input_hashes
        status["renderer_sha256"] = renderer_hash
        if completed.returncode:
            status.update(status="unavailable", reason=f"Cached visualization failed (exit {completed.returncode}); inspect visualization.log")
    except (OSError, ValueError, TypeError, subprocess.SubprocessError) as exc:
        status.update(status="unavailable", reason=str(exc))
        for name in table_names:
            pd.DataFrame(columns=["term_id", "ontology", "reason"]).to_csv(output_dir / name, sep="\t", index=False)
    missing = status.get("missing_packages")
    status["missing_packages"] = [missing] if isinstance(missing, str) else list(missing) if isinstance(missing, (list, tuple, set)) else []
    provenance_path.write_text(json.dumps(status, indent=2), encoding="utf-8")
    successful = status.get("status") == "complete"
    clusters = read_table(str(output_dir / table_names[0])) if successful and (output_dir / table_names[0]).is_file() else pd.DataFrame()
    keyword_path = output_dir / table_names[1]
    keywords = read_table(str(keyword_path)) if keyword_path.is_file() else pd.DataFrame()
    mapping_path = cache_dir / "Functional annotation" / "gene_to_go.tsv"
    mapping = read_table(str(mapping_path)) if mapping_path.is_file() else None
    write_go_binary_cut_page(output_dir, status, clusters, keywords, mapping)
    pages = [page_path]
    if any(details.get("views", {}).get("dendrogram", {}).get("status") == "complete" for details in status.get("branches", {}).values()):
        pages.append(write_go_binary_cut_page(output_dir, status, clusters, keywords, mapping, view="dendrogram"))
    if successful:
        outputs = [output_dir / name for name in table_names] + pages
        for branch, details in status.get("branches", {}).items():
            for view, native in details.get("views", {"clusters": details}).items():
                suffix = "" if view == "clusters" else f"_{view}"
                outputs.extend(assets / f"go_binary_cut_{branch}{suffix}.{device}" for device, export in native.get("exports", {}).items() if export.get("status") == "complete")
        if all(path.is_file() for path in outputs):
            status["output_sha256"] = {str(path.relative_to(output_dir)): hashlib.sha256(path.read_bytes()).hexdigest()
                                      for path in outputs}
        provenance_path.write_text(json.dumps(status, indent=2), encoding="utf-8")
    return [path.name for path in pages]


def retry_go_binary_cut(config: dict) -> Path:
    """Rerender certified cached scores into a new report; never overwrite a result."""
    source = Path(config["output_dir"])
    if not source.is_dir():
        raise ValueError("Cached result folder is unavailable; choose its original configuration.")
    prior_paths = [source / "go_binary_cut_provenance.json", source / "Intermediate files/Provenance/go binary cut provenance.json", source / "Intermediate files/go binary cut provenance.json"]
    prior_path = next((p for p in prior_paths if p.is_file()), None)
    helper_path = source / "Figures/GO binary cut/configuration.json"
    if prior_path and helper_path.is_file():
        prior, helper = load_config(str(prior_path)), load_config(str(helper_path))
        for key, expected in prior.get("input_sha256", {}).items():
            path = Path(str(helper.get(key, "")))
            if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != expected:
                raise ValueError(f"Cached input integrity check failed: {key}. Original result left untouched.")
        old_options = helper.get("options", {})
        if old_options:
            config = dict(config, go_binary_cut=old_options)
    destination = source / "Visualization retries" / ("GO binary cut " + datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f"))
    destination.mkdir(parents=True, exist_ok=False)
    options = {**config.get("go_binary_cut", {}), "enabled": True}
    retry = dict(config, output_dir=str(destination), go_binary_cut=options)
    go_binary_cut_companion(retry, destination, cache_dir=source)
    from finalize_results import create_workbook
    from visualization_studio import build_static_report
    create_workbook("enrichment", retry, destination)
    build_static_report("enrichment", destination, destination / "GO binary-cut interactive report.html")
    return destination


def go_supplemental_plots(config: dict, enrichment_result: pd.DataFrame, output_dir: Path) -> list[str]:
    """GO enrichment topology, annotation-landscape, and semantic views."""
    support_dir = Path(config.get("go_support_dir", output_dir))
    nodes, edges, mapping = _go_support_tables(support_dir)
    created = go_binary_cut_companion(config, output_dir, enrichment_result, nodes if not nodes.empty else None, cache_dir=support_dir)
    if nodes.empty or edges.empty or mapping.empty:
        return created
    created.extend(_go_dag_focus_context(enrichment_result, nodes, edges, mapping, output_dir))
    created.extend(_go_annotation_landscape(config, nodes, edges, mapping, output_dir))
    created.extend(_go_semantic_similarity(enrichment_result, nodes, edges, mapping, output_dir, config))
    created.extend(_go_cellular_component_schematic(
        nodes, edges, mapping, output_dir, config=config,
        enrichment_result=enrichment_result,
    ))
    return list(dict.fromkeys(created))


def _enrichment_bar_terms(
    result: pd.DataFrame, id_col: str, padj_col: str, total_budget: int,
) -> tuple[pd.DataFrame, str | None]:
    """Select a readable, balanced total of GO terms across available ontologies."""
    ontology_col = first_existing(result, ["ontology", "Ontology", "Category", "category"])
    total_budget = max(1, int(total_budget))
    globally_ranked = result.sort_values(padj_col, na_position="last", kind="stable").head(total_budget).copy()
    if not ontology_col or not result[id_col].astype(str).str.startswith("GO:").any():
        return globally_ranked, ontology_col
    ontology_codes = result[ontology_col].fillna("").astype(str).str.strip().str.upper()
    available = [branch for branch in ("BP", "MF", "CC") if ontology_codes.eq(branch).any()]
    if not available:
        return globally_ranked, ontology_col
    branch_sizes = {branch: int(ontology_codes.eq(branch).sum()) for branch in available}
    allocation = {branch: 0 for branch in available}
    remaining = min(total_budget, sum(branch_sizes.values()))
    while remaining:
        progressed = False
        for branch in available:
            if remaining and allocation[branch] < branch_sizes[branch]:
                allocation[branch] += 1
                remaining -= 1
                progressed = True
        if not progressed:
            break
    selected = [
        result.loc[ontology_codes.eq(branch)].sort_values(padj_col, na_position="last", kind="stable").head(allocation[branch])
        for branch in available
    ]
    frame = pd.concat(selected, axis=0).copy()
    frame["__bra_ontology_label"] = frame[ontology_col].fillna("").astype(str).str.strip().str.upper().map(GO_BRANCH_NAMES).fillna(frame[ontology_col].astype(str))
    return frame, "__bra_ontology_label"


def comparison_enrichment_plot(output_dir: Path, top_terms: int = 20) -> list[str]:
    comparison_path = output_dir / "multi_contrast_enrichment.tsv"
    if not comparison_path.is_file():
        return []
    frame = read_table(comparison_path)
    contrast = first_existing(frame, ["Cluster", "contrast", "comparison"])
    term = first_existing(frame, ["ID", "term_id"])
    label = first_existing(frame, ["Description", "term_name", "ID"])
    padj = first_existing(frame, ["p.adjust", "p_adjust_BH", "padj", "FDR"])
    count = first_existing(frame, ["Count", "overlap_count", "setSize", "size"])
    if not all((contrast, term, label, padj, count)) or frame.empty:
        return []
    frame[padj] = pd.to_numeric(frame[padj], errors="coerce")
    frame[count] = pd.to_numeric(frame[count], errors="coerce")
    contrasts = frame[contrast].dropna().astype(str).drop_duplicates().tolist()
    # Zero mapped genes have no enrichment evidence; they should not become tiny dots.
    frame = frame.loc[frame[padj].between(0, 1) & frame[count].gt(0)].copy()
    if frame.empty:
        return []
    qualifiers = [name for name in ("database", "direction", "method")
                  if name in frame and frame[name].nunique(dropna=False) > 1]
    key_columns = [term, *qualifiers]
    frame["__bra_key"] = frame[key_columns].fillna("").astype(str).agg("\x1f".join, axis=1)
    genes = first_existing(frame, ["geneID", "genes"])
    frame["__bra_genes"] = frame[genes].fillna("").astype(str) if genes else ""
    frame["__bra_term"] = frame[term].astype(str)
    frame["__bra_label"] = frame[label].astype(str)
    if qualifiers:
        frame["__bra_label"] += " [" + frame[qualifiers].fillna("").astype(str).agg(" · ".join, axis=1) + "]"
    frame = frame.drop_duplicates([contrast, "__bra_key", padj, count, "__bra_genes"])
    if frame.duplicated([contrast, "__bra_key"]).any():
        raise ValueError("Conflicting enrichment rows for the same contrast, term and analysis scope")
    comparison_catalog = []
    for key, block in frame.groupby("__bra_key", sort=False):
        first = block.iloc[0]
        comparison_catalog.append({"id": key, "term_id": str(first[term]), "label": str(first["__bra_label"]), "padj": float(block[padj].min()), "ontology": str(first.get("ONTOLOGY", first.get("ontology", first.get("database", "Other")))), "significance": "Significant" if float(block[padj].min()) <= .05 else "Not significant", "points": [{"contrast": str(row[contrast]), "padj": float(row[padj]), "count": float(row[count]), "genes": str(row["__bra_genes"])} for _, row in block.iterrows()]})
    order = frame.groupby("__bra_key", sort=False)[padj].min().sort_values(kind="stable").head(max(1, top_terms)).index.tolist()
    frame = frame.loc[frame["__bra_key"].isin(order)].copy()
    positions = {key: index for index, key in enumerate(order)}
    frame["__bra_y"] = frame["__bra_key"].map(positions)
    frame["minus_log10_adjusted_p"] = safe_neg_log10(frame[padj])
    labels = frame.drop_duplicates("__bra_key").set_index("__bra_key")["__bra_label"].to_dict()
    ticks = [_wrap_full_plot_label(labels[key], 32) for key in order]
    compare_fig = px.scatter(frame, x=contrast, y="__bra_y", size=count, color="minus_log10_adjusted_p",
        custom_data=["__bra_term", "__bra_label", "__bra_genes", count, padj],
        labels={contrast: "Contrast", "minus_log10_adjusted_p": "−log₁₀ adjusted p"})
    compare_fig.for_each_trace(lambda tr: tr.update(
        customdata=[["BRA_SELECTION", *row] for row in tr.customdata],
        hovertemplate="<b>%{customdata[2]}</b><br>%{x}<br>Mapped genes: %{customdata[4]}<br>Adjusted p: %{customdata[5]:.4g}<extra></extra>"))
    _add_dot_size_legend(compare_fig, frame[count], "Mapped genes", legend_x=.94, legend_domain=[.90, .98])
    compare_fig.layout.xaxis.update(domain=[0, .82], categoryorder="array", categoryarray=contrasts,
        tickmode="array", tickvals=contrasts,
        ticktext=[re.sub(r"\bTreatment\s+(\d+)\b", r"Treatment<br>\1", value.replace(" versus ", "<br>vs<br>")) for value in contrasts],
        tickangle=0, tickfont={"size":11}, title={"text":""}, automargin=True, zeroline=False)
    compare_fig.layout.yaxis.update(tickmode="array", tickvals=list(range(len(order))), ticktext=ticks,
        range=[len(order)-.5, -.5], tickfont={"size":12}, title={"text":""}, automargin=True, zeroline=False)
    compare_fig.update_layout(title={"text": ""}, meta={**dict(compare_fig.layout.meta or {}),
        "bra_kind": "multi_contrast_enrichment", "bra_top_terms": len(order), "bra_enrichment_term_catalog": comparison_catalog, "bra_auto_term_ids": order, "bra_visible_terms": order, "bra_manual_term_limit": 24, "bra_significance_cutoff": .05, "bra_term_keys": order,
        "bra_scope": "Top terms across all calculated contrasts; one dot per term and contrast"},
        height=max(720, sum(max(1, text.count("<br>")+1) for text in ticks)*19 + len(ticks)*10 + 140),
        margin={"l":215,"r":45,"t":38,"b":120},
        coloraxis_colorbar={"title":{"text":"−log₁₀ adjusted p","side":"right"},
            "x":.94,"xanchor":"center","y":.36,"yanchor":"middle","len":.48,"thickness":16})
    write_plot(compare_fig, output_dir / "multi_contrast_enrichment_interactive.html")
    return ["multi_contrast_enrichment_interactive.html"]

def _parallel_enrichment_plots(config: dict, comparisons: pd.DataFrame) -> list[str]:
    os.environ.setdefault("PYTHONHASHSEED", "0")
    output_dir = Path(config["output_dir"]).resolve()
    rows = comparisons.to_dict("records")
    tasks = []
    # Validate every saved child before opening logs or launching a plot worker.
    for row in rows:
        path = resolve_comparison_config(output_dir, row)
        child = load_config(str(path))
        directory = (output_dir / row["directory"]).resolve()
        expected_input = (output_dir / row["input"].replace("\\", "/")).resolve()
        if (not child.get("output_dir") or Path(str(child["output_dir"])).resolve() != directory
                or not child.get("result_file") or Path(str(child["result_file"])).resolve() != expected_input
                or ("contrast" in child and str(child["contrast"]) != row["contrast"])):
            raise ValueError("Saved comparison paths do not match the current result folder: " + row["contrast"]
                             + ". Re-run from its original result folder; stale child paths were not used.")
        tasks.append((row, path, directory))
    print(f"Plot comparisons: {len(rows)}; up to {worker_count(config, len(rows))} at once.", flush=True)

    def generate(task):
        row, path, directory = task
        log = directory / "Intermediate files" / "Plot generation.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        mode = "enrichment-primary" if row["directory"] == "." else "enrichment-comparison"
        print(f"Functional task: {row['contrast']} | Generating comparison plots", flush=True)
        with log.open("w", encoding="utf-8") as stream:
            result = run_command([sys.executable, str(Path(__file__).resolve()), mode, str(path)],
                                 stdout=stream, stderr=subprocess.STDOUT)
        if result.returncode:
            raise RuntimeError(f"Plot generation failed for {row['contrast']}. See {log}.")
        names = [line.split("\t", 1)[1] for line in log.read_text(encoding="utf-8").splitlines()
                 if line.startswith("PLOT\t")]
        return [str((directory / name).relative_to(output_dir)) for name in names]

    return [name for group in parallel_map(generate, tasks, config) for name in group]


def enrichment_plots(config: dict) -> list[str]:
    if not config.get("plot_comparison_child"):
        comparison_index, comparisons = read_comparison_manifest(config["output_dir"])
        if comparison_index is not None:
            return _parallel_enrichment_plots(config, pd.DataFrame(comparisons))
    output_dir = Path(config["output_dir"])
    # ``result_file`` in the enrichment configuration is the upstream DE table
    # used to select genes.  The R enrichment engine writes its own result table
    # to ``enrichment_results.tsv``.  Using config["result_file"] here therefore
    # makes the plot stage reopen the DE input and fail because it has no GO/pathway
    # term columns.  Keep a dedicated optional override for future callers, while
    # defaulting unambiguously to the enrichment output produced immediately before
    # this plotting step.
    result_path = config.get("enrichment_result_file") or str(output_dir / "enrichment_results.tsv")
    result = read_table(result_path)
    if "direction" in result and not config.get("directional_ora_plot"):
        created = comparison_enrichment_plot(output_dir, max(1, int(config.get("top_terms", 20))))
        for direction in ("pooled", "higher", "lower"):
            subset = result.loc[result["direction"].eq(direction)].copy()
            if subset.empty:
                continue
            directory = output_dir / "Intermediate files" / "Directional ORA" / direction
            directory.mkdir(parents=True, exist_ok=True)
            table = directory / "enrichment_results.tsv"
            subset.to_csv(table, sep="\t", index=False)
            child = dict(config, output_dir=str(directory), enrichment_result_file=str(table),
                         directional_ora_plot=True, go_support_dir=str(output_dir))
            created.extend(str((directory / filename).relative_to(output_dir)) for filename in enrichment_plots(child))
        return created
    if config.get("gsea_companion") is True:
        return gsea_supplemental_plots(config, result, output_dir)
    selected = plot_selection(config, {"bar", "dot", "enrichment_map", "gene_term"})
    created: list[str] = []
    id_col = first_existing(result, ["ID", "term_id", "pathway_id", "pathway"])
    desc_col = first_existing(result, ["Description", "term_name", "pathway_name", "pathway"])
    padj_col = first_existing(result, ["p.adjust", "p_adjust_BH", "padj", "FDR", "qvalue"])
    if not id_col or not padj_col:
        raise ValueError("The enrichment result must contain term and adjusted-p-value columns.")
    if not desc_col:
        desc_col = id_col
    result[padj_col] = pd.to_numeric(result[padj_col], errors="coerce")
    result["minus_log10_adjusted_p"] = safe_neg_log10(result[padj_col])
    result["label"] = result[desc_col].fillna(result[id_col]).astype(str)
    genes_col_all = first_existing(result, ["geneID", "genes", "leadingEdge", "leading_edge", "core_enrichment"])
    result["__bra_term"] = result[id_col].astype(str)
    result["__bra_label"] = result["label"].astype(str)
    result["__bra_genes"] = result[genes_col_all].fillna("").astype(str) if genes_col_all else ""
    term_catalog, significance_cutoff = _enrichment_term_catalog(config, result)
    catalog_by_id = {item["id"]: item for item in term_catalog}
    result["__bra_pvalue"] = result["__bra_term"].map(lambda value: catalog_by_id.get(value, {}).get("pvalue"))
    result["__bra_significance"] = result["__bra_term"].map(lambda value: catalog_by_id.get(value, {}).get("significance", "Not available"))
    # Keep specialized dot/network figures readable in one viewport.  The GO
    # bar uses a separate balanced total budget so every available ontology is
    # represented without compressing dozens of wrapped labels into the iframe.
    top_terms = max(5, min(14, int(config.get("top_terms", 30))))
    bar_budget = max(5, min(24, int(config.get("top_terms", 30))))
    bar_result, bar_ontology_col = _enrichment_bar_terms(result, id_col, padj_col, bar_budget)
    result = result.sort_values(padj_col, na_position="last", kind="stable").head(top_terms).copy()
    count_col = first_existing(result, ["Count", "setSize", "size"])
    nes_col = first_existing(result, ["NES", "enrichmentScore"])
    if count_col:
        result[count_col] = pd.to_numeric(result[count_col], errors="coerce").fillna(1)
        bar_result[count_col] = pd.to_numeric(bar_result[count_col], errors="coerce").fillna(1)
    else:
        result["Count"] = 1
        bar_result["Count"] = 1
        count_col = "Count"

    if "bar" in selected:
        bar_color = bar_ontology_col or (nes_col if nes_col else None)
        bar_frame = bar_result.sort_values([bar_color, "minus_log10_adjusted_p"], kind="stable") if bar_color and not pd.api.types.is_numeric_dtype(bar_result[bar_color]) else bar_result.sort_values("minus_log10_adjusted_p")
        fig = px.bar(
            bar_frame,
            x="minus_log10_adjusted_p",
            y="label",
            orientation="h",
            color=bar_color,
            custom_data=["__bra_term", "__bra_label", "__bra_genes", count_col, padj_col, "__bra_pvalue", "__bra_significance"],
            labels={"minus_log10_adjusted_p": "−log₁₀ adjusted p-value", "label": "Term", "__bra_ontology_label": "GO ontology"},
            title="Top enriched terms and pathways",
        )
        fig.for_each_trace(lambda tr: tr.update(customdata=[["BRA_SELECTION", *row] for row in tr.customdata] if tr.customdata is not None else tr.customdata, selected={"marker":{"color":"#7b2cbf","opacity":1.0}}, unselected={"marker":{"opacity":0.30}}, hovertemplate="<b>%{y}</b><br>Term ID %{customdata[1]}<br>−log₁₀ adjusted p %{x:.3f}<br>p-value %{customdata[6]:.3g}<br>Adjusted p %{customdata[5]:.3g}<br>Significance %{customdata[7]}<br>Mapped genes %{customdata[4]}<br><extra></extra>", meta={"bra_role":"ontology_bar","bra_color_group":str(tr.name)}))
        tickvals=bar_frame["label"].astype(str).tolist();ticktext=[_wrap_full_plot_label(value,38) for value in tickvals];fig.update_yaxes(tickmode="array",tickvals=tickvals,ticktext=ticktext,title_text="",categoryorder="array",categoryarray=tickvals,automargin=True,domain=[.08,.995]);fig.update_xaxes(title_text="−log₁₀ adjusted p-value",title_standoff=12,automargin=True,showticklabels=True,domain=[0.0,.95]);fig.update_layout(title={"text":""},meta=_enrichment_plot_meta("enrichment_bar",term_catalog,significance_cutoff,bar_frame[id_col].astype(str).tolist(),24),legend_title_text="GO ontology",height=max(680,sum((text.count("<br>")+1)*17+9 for text in ticktext)+125),margin={"l":330,"r":36,"t":18,"b":58})
        write_plot(fig, output_dir / "enrichment_bar_interactive.html")
        created.append("enrichment_bar_interactive.html")

    if "dot" in selected:
        dot_category = first_existing(result, ["ontology", "Category", "category"])
        dot_frame = result.sort_values([dot_category, "minus_log10_adjusted_p"], kind="stable") if dot_category else result.sort_values("minus_log10_adjusted_p")
        dot_color = nes_col if nes_col else "minus_log10_adjusted_p"
        fig = px.scatter(
            dot_frame,
            x="minus_log10_adjusted_p",
            y="label",
            size=count_col,
            color=dot_color,
            custom_data=["__bra_term", "__bra_label", "__bra_genes", count_col, padj_col, "__bra_pvalue", "__bra_significance"],
            labels={"minus_log10_adjusted_p": "−log₁₀ adjusted p-value", "label": "Term"},
            title="Enrichment dot plot",
        )
        fig.for_each_trace(lambda tr: tr.update(customdata=[["BRA_SELECTION", *row] for row in tr.customdata] if tr.customdata is not None else tr.customdata, hovertemplate="<b>%{y}</b><br>Term ID %{customdata[1]}<br>−log₁₀ adjusted p %{x:.3f}<br>p-value %{customdata[6]:.3g}<br>Adjusted p %{customdata[5]:.3g}<br>Significance %{customdata[7]}<br>Mapped genes %{customdata[4]}<br><extra></extra>", meta={"bra_role":"enrichment_dot"}))
        tickvals=dot_frame["label"].astype(str).tolist();fig.update_yaxes(tickmode="array",tickvals=tickvals,ticktext=[_wrap_full_plot_label(v,36) for v in tickvals],categoryorder="array",categoryarray=tickvals,automargin=True,domain=[0,1],title_text="");fig.update_xaxes(title_text="−log₁₀ adjusted p-value",title_standoff=12,automargin=True,showticklabels=True,domain=[0.0,DOT_PLOT_DOMAIN_RIGHT]);fig.update_layout(title={"text":""},meta=_enrichment_plot_meta("enrichment_dot",term_catalog,significance_cutoff,dot_frame[id_col].astype(str).tolist(),24,bra_dot_color="nes" if nes_col else "score"),height=max(680,40*len(result)+145),margin={"l":255,"r":8,"t":28,"b":64},coloraxis_colorbar={"title":{"text":("NES" if nes_col else "−log₁₀ adjusted p"),"side":"right"},"x":DOT_COLORBAR_X,"xanchor":"center","y":.46,"yanchor":"middle","len":.48,"thickness":18})
        _add_dot_size_legend(fig, dot_frame[count_col], "Number of genes")
        write_plot(fig, output_dir / "enrichment_dot_interactive.html")
        created.append("enrichment_dot_interactive.html")

    genes_col = first_existing(result, ["geneID", "genes", "leadingEdge", "leading_edge", "core_enrichment"])
    network_limit = max(5, int(config.get("network_term_limit", 20)))
    network_result = result.head(network_limit)
    if "enrichment_map" in selected:
        graph = nx.Graph()
        term_genes: dict[str, set[str]] = {}
        for _, row in network_result.iterrows():
            term = str(row[id_col])
            term_genes[term] = parse_gene_set(row[genes_col]) if genes_col else set()
            graph.add_node(term, label=str(row["label"]), kind="term", score=float(row["minus_log10_adjusted_p"]), term_id=term, genes="/".join(sorted(term_genes[term])))
        terms = list(term_genes)
        overlap_cutoff = float(config.get("overlap_cutoff", 0.15))
        for index, left in enumerate(terms):
            for right in terms[index + 1 :]:
                union = term_genes[left] | term_genes[right]
                overlap = term_genes[left] & term_genes[right]
                if union and len(overlap) / len(union) >= overlap_cutoff:
                    graph.add_edge(left, right, weight=len(overlap) / len(union))
        network_figure = network_figure_from_graph(graph, directed=False, title="", kind="enrichment_network")
        write_plot(network_figure, output_dir / "enrichment_network_interactive.html")
        created.append("enrichment_network_interactive.html")

    if "gene_term" in selected and genes_col:
        bipartite = nx.Graph()
        genes_per_term = max(5, int(config.get("genes_per_term", 60)))
        for _, row in network_result.iterrows():
            term = str(row[id_col])
            bipartite.add_node(term, label=str(row["label"]), kind="term", score=float(row["minus_log10_adjusted_p"]), term_id=term, genes="/".join(sorted(parse_gene_set(row[genes_col]))))
            for gene in sorted(parse_gene_set(row[genes_col]))[:genes_per_term]:
                bipartite.add_node(gene, label=gene, kind="gene", score=1.0, term_id="", genes=gene)
                bipartite.add_edge(term, gene, weight=1.0)
        gene_network = network_figure_from_graph(bipartite, directed=False, title="", show_labels=True, kind="gene_term_network")
        write_plot(gene_network, output_dir / "gene_term_network_interactive.html")
        created.append("gene_term_network_interactive.html")
    full_result = read_table(result_path)
    created.extend(_enrichment_richfactor_and_circos(config, full_result, output_dir))
    created.extend(_enrichment_gene_term_chord(config, full_result, output_dir))
    if config.get("directional_ora_plot") and result[id_col].astype(str).str.match(r"^GO:[0-9]+$").any():
        count_col = first_existing(result, ["overlap_count", "Count"])
        if count_col:
            terms = result.loc[result[id_col].astype(str).str.match(r"^GO:[0-9]+$")]
            counts = pd.to_numeric(terms[count_col], errors="coerce").dropna()
            if not counts.empty:
                fig = go.Figure(go.Histogram(x=counts, xbins={"start": -0.5, "end": int(counts.max()) + 0.5,
                    "size": max(1, math.ceil((counts.max()+1)/40))}))
                fig.update_layout(xaxis_title="Selected genes per GO term", yaxis_title="Number of GO terms",
                                  bargap=.08, showlegend=False)
                write_plot(fig, output_dir / "ora_go_histogram_interactive.html")
                created.append("ora_go_histogram_interactive.html")
    if not config.get("directional_ora_plot"):
        created.extend(gsea_supplemental_plots(config, full_result, output_dir))
    created.extend(go_supplemental_plots(config, full_result, output_dir))
    return list(dict.fromkeys(created))


def network_figure_from_graph(
    graph: nx.Graph,
    directed: bool,
    title: str,
    layout_name: str = "spring",
    show_labels: bool = False,
    label_count: int = 30,
    kind: str = "network",
) -> go.Figure:
    if graph.number_of_nodes() == 0:
        fig = go.Figure()
        fig.add_annotation(text="No nodes passed the current filter.", showarrow=False)
        fig.update_layout(title=title)
        return fig
    layout_name = str(layout_name).lower().replace("-", "_")
    if layout_name in {"spring", "kamada_kawai"}:
        try:
            import scipy  # NetworkX uses SciPy sparse matrices for larger graphs.
        except ModuleNotFoundError:
            raise RuntimeError("SciPy is required for interactive network layout. Run Install or update to repair the prok-rnaseq-downstream environment.") from None
    if layout_name == "kamada_kawai":
        layout = nx.kamada_kawai_layout(graph, weight="weight")
    elif layout_name == "circular":
        layout = nx.circular_layout(graph)
    else:
        layout = nx.spring_layout(graph, seed=42, weight="weight", k=None)
    edge_x: list[float | None] = []
    edge_y: list[float | None] = []
    for source, target in graph.edges():
        x0, y0 = layout[source]
        x1, y1 = layout[target]
        edge_x.extend([x0, x1, None])
        edge_y.extend([y0, y1, None])
    edge_trace = go.Scatter(x=edge_x, y=edge_y, mode="lines", line={"width": 1.65, "color": "#52665b"}, hoverinfo="none", name="Connections", showlegend=False, meta={"bra_role": "edge"})
    grouped_nodes: dict[str, list[dict]] = defaultdict(list)
    top_nodes = set()
    if show_labels:
        top_nodes = {node for node, _ in sorted(graph.degree, key=lambda item: item[1], reverse=True)[: max(1, label_count)]}
    for node, attrs in graph.nodes(data=True):
        x, y = layout[node]
        degree = graph.degree(node)
        label = str(attrs.get("label", node))
        explicit_group = attrs.get("kind", attrs.get("module", ""))
        group = "" if pd.isna(explicit_group) else str(explicit_group).strip()
        if not group or group.casefold() in {"nan", "none", "node"}:
            if directed and isinstance(graph, nx.DiGraph):
                group = "Regulator" if graph.out_degree(node) > 0 else "Target"
            else:
                group = "Network node"
        lowered = group.casefold()
        if lowered == "gene": legend_name = "Gene"
        elif lowered == "term": legend_name = "GO / pathway term"
        elif lowered in {"regulator", "target", "network node"}: legend_name = group
        elif lowered.startswith("module"): legend_name = group
        else: legend_name = f"Module {group}"
        term_node = lowered == "term" or kind == "enrichment_network"
        function_value = next((str(attrs.get(name)).strip() for name in ("gene_function", "protein_name", "product", "function") if str(attrs.get(name, "")).strip().casefold() not in {"", "nan", "none", "na", "null"}), "Function not available")
        module_value = str(attrs.get("module", "") or "").strip()
        raw_genes = str(attrs.get("genes", "") or "").strip()
        selection_genes = raw_genes if raw_genes else ("" if lowered == "term" else str(node))
        term_id = str(attrs.get("term_id", node if lowered == "term" else ""))
        grouped_nodes[legend_name].append({
            "x": float(x), "y": float(y), "label": label,
            "display": label if (term_node if kind == "gene_term_network" else node in top_nodes) else "",
            "hover": (f"<b>{node}</b><br>Term: {label}<br>Mapped genes: {len(parse_gene_set(raw_genes))}<br>Connections: {degree}" if term_node else f"<b>{node}</b><br>Gene function: {function_value}<br>Connections: {degree}"),
            "size": min(32, 8 + 2.2 * math.sqrt(max(degree, 1))),
            "custom": ["BRA_SELECTION", term_id, label, selection_genes, {"node_id":str(node), "node_kind":"term" if term_node else "gene", "description":label, "function":"" if term_node else function_value, "module":module_value, "degree":degree}],
        })
    palette = ["#75bed1", "#dc7f8c", "#edb458", "#8b78bd", "#65b891", "#e98957", "#6f91c9", "#c48ec7", "#9aae61", "#d46b60", "#65a6a3", "#a58b6f"]
    node_traces: list[go.Scatter] = []
    for group_index, (legend_name, records) in enumerate(grouped_nodes.items()):
        module_raw = legend_name[len("Module "):].strip() if legend_name.startswith("Module ") else ""
        node_traces.append(go.Scatter(
            x=[record["x"] for record in records],
            y=[record["y"] for record in records],
            mode="markers+text" if show_labels else "markers",
            marker={"size": [record["size"] for record in records], "color": palette[group_index % len(palette)], "line": {"width": 0.65, "color": "rgba(30,45,36,.65)"}},
            text=[record["display"] for record in records] if show_labels else None,
            textposition="top center",
            hovertext=[record["hover"] for record in records],
            hoverinfo="text",
            customdata=[record["custom"] for record in records],
            name=legend_name,
            legendgroup=legend_name,
            showlegend=True,
            meta={"bra_role": "node", "bra_group": legend_name, "bra_module_raw": module_raw},
        ))
    fig = go.Figure(data=[edge_trace, *node_traces])
    annotations: list[dict] = [{"text": "Directed" if directed else "Undirected", "xref": "paper", "yref": "paper", "x": 0.01, "y": 0.01, "showarrow": False}]
    if directed:
        for source, target in graph.edges():
            x0, y0 = layout[source]
            x1, y1 = layout[target]
            annotations.append({"x": float(x1), "y": float(y1), "ax": float(x0), "ay": float(y0), "xref": "x", "yref": "y", "axref": "x", "ayref": "y", "showarrow": True, "arrowhead": 2, "arrowsize": 0.8, "arrowwidth": 1.35, "arrowcolor": "#52665b", "opacity": 0.88, "text": ""})
    fig.update_layout(title=title, meta={"bra_kind": kind}, showlegend=True, legend={"title": {"text": "Node color"}, "x": 1.01, "xanchor": "left", "y": 1.0, "yanchor": "top", "bgcolor": "rgba(255,255,255,.88)"}, margin={"l": 40, "r": 180, "t": 45, "b": 45}, xaxis={"visible": False, "showgrid": False, "zeroline": False}, yaxis={"visible": False, "showgrid": False, "zeroline": False}, dragmode="pan", annotations=annotations)
    return fig


def network_plots(config: dict) -> list[str]:
    output_dir = Path(config["output_dir"])
    selected = plot_selection(config, {"gene_network", "module_trait", "eigengenes"})
    created: list[str] = []

    if "gene_network" in selected:
        edge_path = config.get("edge_file") or str(output_dir / "network_edges.tsv")
        node_path = config.get("node_file") or str(output_dir / "network_nodes.tsv")
        edges = read_table(edge_path)
        nodes = read_table(node_path) if os.path.exists(node_path) else pd.DataFrame()
        source_col = first_existing(edges, ["source", "regulator", "from"])
        target_col = first_existing(edges, ["target", "gene", "to"])
        weight_col = first_existing(edges, ["weight", "correlation", "importance"])
        if not source_col or not target_col:
            raise ValueError("The edge table must contain source and target columns.")
        if not weight_col:
            edges["weight"] = 1.0
            weight_col = "weight"
        edges[weight_col] = pd.to_numeric(edges[weight_col], errors="coerce").fillna(0.0)
        edges = edges.reindex(edges[weight_col].abs().sort_values(ascending=False).index).head(int(config.get("max_plot_edges", 500)))
        directed = bool(config.get("directed", False)) or str(config.get("method", "")).upper() == "GENIE3"
        graph: nx.Graph = nx.DiGraph() if directed else nx.Graph()
        node_attrs: dict[str, dict] = {}
        network_title = config.get("network_title") or "Interactive gene network"
        # A method can legitimately complete with zero edges/modules (for
        # example CEMiTool on a very small exploratory dataset). Do not run a
        # spring layout over thousands of unconnected genes; show an explicit
        # diagnostic placeholder instead.
        if edges.empty:
            fig = go.Figure()
            fig.add_annotation(
                text=(f"{len(nodes)} mapped STRING nodes. No edges met the selected settings." if config.get("method") == "STRING" else "No co-expression edges/modules were detected for the selected settings. See the network summary and method diagnostics."),
                showarrow=False,
                x=0.5,
                y=0.5,
                xref="paper",
                yref="paper",
            )
            fig.update_layout(title=network_title, meta={"bra_kind":"coexpression_network"}, xaxis={"visible": False}, yaxis={"visible": False})
        else:
            if not nodes.empty:
                node_id_col = first_existing(nodes, ["gene_id", "node", "id"]) or nodes.columns[0]
                for _, row in nodes.iterrows():
                    node = str(row[node_id_col])
                    node_attrs[node] = {key: row[key] for key in nodes.columns if key != node_id_col}
                    display_label = str(node_attrs[node].pop("label", "") or node)
                    graph.add_node(node, label=display_label, **node_attrs[node])
            for _, row in edges.iterrows():
                source = str(row[source_col])
                target = str(row[target_col])
                if source not in graph:
                    graph.add_node(source, label=source, **node_attrs.get(source, {}))
                if target not in graph:
                    graph.add_node(target, label=target, **node_attrs.get(target, {}))
                graph.add_edge(source, target, weight=float(abs(row[weight_col])))
            fig = network_figure_from_graph(
                graph,
                directed=directed,
                title=network_title,
                layout_name=str(config.get("graph_layout", "spring")),
                show_labels=bool(config.get("show_node_labels", False)),
                label_count=int(config.get("node_label_count", 30)),
                kind="coexpression_network",
            )
        write_plot(fig, output_dir / "gene_network_interactive.html")
        created.append("gene_network_interactive.html")

    module_trait_path = output_dir / "module_trait_associations.tsv"
    if "module_trait" in selected and module_trait_path.exists():
        mt = read_table(str(module_trait_path))
        if {"module", "trait", "correlation"}.issubset(mt.columns) and not mt.empty:
            pivot = mt.pivot(index="module", columns="trait", values="correlation")
            module_values = pivot.index.astype(str).tolist()
            module_hover = np.repeat(np.asarray(module_values, dtype=object)[:, None], len(pivot.columns), axis=1)
            fig = go.Figure(data=go.Heatmap(z=pivot.to_numpy(), x=pivot.columns.astype(str), y=module_values, customdata=module_hover, zmid=0, colorbar={"title": "Correlation"}, hovertemplate="<b>%{customdata}</b><br>Trait %{x}<br>r %{z:.3f}<extra></extra>"))
            trait_values=pivot.columns.astype(str).tolist();trait_labels=[re.sub(r"^\s*\.?\s*condition\s*=\s*", "", value, flags=re.I) for value in trait_values]
            fig.update_xaxes(showgrid=False, zeroline=False, tickmode="array", tickvals=trait_values, ticktext=trait_labels)
            fig.update_yaxes(showgrid=False, zeroline=False, tickmode="array", tickvals=module_values, ticktext=module_values)
            fig.update_layout(title="Module–trait associations", meta={"bra_kind":"module_trait","bra_module_axes": [{"axis": "yaxis", "values": module_values}]})
            write_plot(fig, output_dir / "module_trait_interactive.html")
            created.append("module_trait_interactive.html")

    eigengene_path = output_dir / "module_eigengenes.tsv"
    if "eigengenes" in selected and eigengene_path.exists():
        eig = read_table(str(eigengene_path))
        sample_col = eig.columns[0]
        if len(eig.columns) >= 2:
            long = eig.melt(id_vars=sample_col, var_name="module", value_name="eigengene")
            fig = px.line(long, x=sample_col, y="eigengene", color="module", markers=True, title="Module eigengenes across samples")
            for trace in fig.data:
                trace.meta = {"bra_module_raw": str(trace.name)}
            write_plot(fig, output_dir / "module_eigengenes_interactive.html")
            created.append("module_eigengenes_interactive.html")
    created.extend(network_module_expression_plots(config, output_dir))
    return list(dict.fromkeys(created))


def main() -> int:
    if len(sys.argv) != 3:
        print("Usage: interactive_plots.py MODE CONFIG.json", file=sys.stderr)
        return 2
    mode = sys.argv[1].lower()
    config = load_config(sys.argv[2])
    if mode == "de":
        created = de_plots(config)
    elif mode == "circular":
        created = [circular_plot(config)]
    elif mode in {"gene-range", "gene_range"}:
        created = [gene_range_plot(config)]
    elif mode == "enrichment":
        created = enrichment_plots(config)
    elif mode in {"enrichment-primary", "enrichment-comparison"}:
        created = enrichment_plots(dict(config, plot_comparison_child=True))
        if mode == "enrichment-comparison":
            ranked = Path(config["output_dir"]) / "Intermediate files" / "GSEA alongside ORA"
            if _config_path(ranked / "GSEA configuration.json").is_file() and not (Path(config["output_dir"]) / "Intermediate files" / "GSEA alongside ORA failed.txt").is_file():
                enrichment_plots(load_config(str(ranked / "GSEA configuration.json")))
    elif mode == "go-binary-cut":
        config = dict(config, go_binary_cut={**config.get("go_binary_cut", {}), "enabled": True})
        created = go_binary_cut_companion(config, Path(config["output_dir"]))
    elif mode == "go-binary-cut-retry":
        created = [str(retry_go_binary_cut(config) / "GO binary-cut interactive report.html")]
    elif mode == "network":
        created = network_plots(config)
    else:
        raise ValueError(f"Unknown plotting mode: {mode}")
    for item in created:
        print(f"PLOT\t{item}")
    return 0


def _cancel_plot_generation(signum, frame):
    raise KeyboardInterrupt


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, _cancel_plot_generation)
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130)
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise
