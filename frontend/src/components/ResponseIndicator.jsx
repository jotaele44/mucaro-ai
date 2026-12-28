import React,{useState,useEffect} from "react";
import {resolveActivity} from "../cri.js";
export function ResponseIndicator({view}) {
  const [expanded,setExpanded]=useState(false);
  const [emoji,setEmoji]=useState(()=>{try{return localStorage.getItem("mucaro.cri.emoji")!=="off"}catch{return true}});
  useEffect(()=>{const sync=()=>{try{setEmoji(localStorage.getItem("mucaro.cri.emoji")!=="off")}catch{}};window.addEventListener("mucaro-cri-preference",sync);window.addEventListener("storage",sync);return()=>{window.removeEventListener("mucaro-cri-preference",sync);window.removeEventListener("storage",sync)}},[]);
  const activity=resolveActivity(view);
  if(!activity)return null;
  const [symbol,english,pulse]=activity;
  const es=(view.locale||navigator.language||"en").startsWith("es");
  const label=es?({"Researching":"Investigando","Retrieving sources":"Recuperando fuentes","Acquiring repository":"Obteniendo repositorio","Working":"En proceso","Using tools":"Usando herramientas","Composing":"Redactando","Queued":"En cola","Awaiting authorization":"Esperando autorización","Awaiting your answer":"Esperando tu respuesta"}[english]||english):english;
  const toggle=()=>{const next=!emoji;setEmoji(next);try{localStorage.setItem("mucaro.cri.emoji",next?"on":"off");window.dispatchEvent(new Event("mucaro-cri-preference"))}catch{}};
  return <div className="cri-wrap"><button type="button" className="cri" title={label} aria-label={label} aria-expanded={expanded} onClick={()=>setExpanded(v=>!v)}><span className="cri-symbol" aria-hidden="true" key={emoji?symbol:"neutral"}>{emoji?symbol:"·"}</span><span className={pulse?"cri-dots cri-pulse":"cri-dots"} aria-hidden="true"><i/><i/><i/></span></button><span className="cri-sr" role="status">{label}</span>{expanded&&<div className="cri-details"><span>{label}</span><label><input type="checkbox" checked={emoji} onChange={toggle}/> {es?"Emoji contextual":"Contextual emoji"}</label></div>}</div>;
}
