// Keep hit targets stationary. Only the inner icon moves from its untransformed center.
export const DOCK_ICON_SIZE=46*1.25;
export const DOCK_GLYPH_SIZE=28*1.25;
const RADIUS=112, MAX_SCALE=0.18, MAX_PULL=5;
export function dockMagnet(dx,dy){
 const distance=Math.hypot(dx,dy);
 if(!Number.isFinite(distance)||distance>=RADIUS)return {scale:1,x:0,y:0};
 const remaining=1-distance/RADIUS;
 const proximity=remaining*remaining*(3-2*remaining);
 const pull=distance===0?0:Math.min(distance*0.15,MAX_PULL)*proximity;
 return {scale:1+MAX_SCALE*proximity,x:distance===0?0:dx/distance*pull,y:distance===0?0:dy/distance*pull};
}
