import React, { useEffect, useState } from "react";
import atlas from "./mucaro-atlas.png";
import { motions, frames, cell, stageBackground } from "./mucaro-movement.mjs";
import {useMucaritoHero} from "./useMucaritoHero.js";

import "./mucaro-reference.css";

const stateLabel = {idle:"Ready to chat", waiting:"Queued", working:"Working",
  notify:"Waiting for your input", failed:"Request needs attention", joy:"Answer complete"};

export function AnimatedOwl({ name, staticPose }) {
  const steps = motions[name] || motions.idle;
  const [frame, setFrame] = useState(steps[0][0]);
  useEffect(() => {
    let timer, index = 0;
    const reduced = matchMedia("(prefers-reduced-motion: reduce)");
    const stop = () => clearTimeout(timer);
    function animate() {
      stop();
      index = 0;
      setFrame(steps[0][0]);
      if (!staticPose && !reduced.matches) {
        const tick = () => {
          index = (index + 1) % steps.length;
          setFrame(steps[index][0]);
          timer = setTimeout(tick, steps[index][1]);
        };
        timer = setTimeout(tick, steps[0][1]);
      }
    }
    animate();
    reduced.addEventListener("change",animate);
    return () => { stop(); reduced.removeEventListener("change",animate); };
  },[steps,staticPose]);
  const [x,y] = frames[frame] || frames.idle;
  const a = (x, max) => (max===1 ? 0 : x/(max-1))*100+"%";
  return <span className="reference-owl" aria-hidden="true" style={{backgroundImage:`url(${atlas})`,
    backgroundSize:`${cell.columns*100}% ${cell.rows*100}%`,
    backgroundPosition:`${a(x,cell.columns)} ${a(y,cell.rows)}`}} data-pose={frame} />;
}

export function MucaroStage({ state = "idle", visible, large, onVisible }) {
  const [preview,setPreview] = useState("");
  const hero=useMucaritoHero(visible&&large);
  const motion=state==="working"?"working":hero.dragging?"mucaritoFlutter":hero.sleeping?"mucaritoSleep":hero.reaction?.motion||preview||state;
  return <aside  className="mucaro-scene" style={{"--mucaro-scene-url":`url(${stageBackground})`}} aria-label="Múcaro dashboard artwork">
    <div className="mucaro-scene-brand">
      <span>MÚCARO AI</span>
      <p>Tu compañero de escritorio</p>
      <p>Puerto Rico siempre cerca</p>
    </div>
    {visible && large && <button ref={hero.ref} className="mucaro-character" type="button" {...hero.handlers} aria-label="Saludar a Mucarito" title={hero.sleeping?"Sleeping by your request. Activate to wake Mucarito.":hero.reaction?.name==="dance"?"Dancing · Mucarito":"Mucarito · Hold to sleep · Right-click to dance"} aria-description={hero.sleeping?"Sleeping by your request. Activate to wake Mucarito. Múcaro stays in its Home position.":"Tap to greet, double-tap to play. Right-click or D to dance. Hold or H to sleep; tap again to wake. Múcaro stays in its Home position."} aria-keyshortcuts="D H Shift+F10" data-working={state==="working"?"":undefined} data-reaction={hero.reaction?.name||""} data-dragging={hero.dragging} data-user-sleep={hero.sleeping?"":undefined}>
      <AnimatedOwl name={motion} staticPose={hero.sleeping&&!hero.dragging&&state!=="working"} />
      {hero.reaction && !hero.dragging ? <span className="mucaro-greet">{hero.reaction.label} ♡</span> : null}
    </button>}
    <div className="mucaro-stage-dock">
      <span className="mucaro-real-status" role="status"><i data-state={state} />{stateLabel[state] || stateLabel.idle}</span>
      <details className="mucaro-appearance">
        <summary>Apariencia</summary>
        <div>
          <label><input type="checkbox" checked={visible} onChange={(e)=>{
            const show = e.target.checked; onVisible(show); setPreview("");
            try { localStorage.setItem("mucaro.dashboard.showOwl",show ? "1" : "0"); } catch {}
          }} /> Mostrar Mucarito</label>
          {visible && large && <label>Vista previa del movimiento
            <select value={preview} onChange={e=>setPreview(e.target.value)}>
              <option value="">Según la actividad</option>
              {Object.keys(motions).map(key=><option key={key} value={key}>{key}</option>)}
            </select>
          </label>}
        </div>
      </details>
    </div>
  </aside>;
}
