// Home artwork (1536×1024): top of the connecting fort wall immediately left of the garita.
// The sprite's idle foot baseline is near row 236 of its 256px square cell.
export const FORT_PERCH = Object.freeze({imageWidth:1536,imageHeight:1024,x:810,y:361,foot:0.92});
const clamp = (v,lo,hi) => Math.max(lo,Math.min(hi,v));
export function projectFortPerch(width,height) {
  if (!Number.isFinite(width)||!Number.isFinite(height)||width<=0||height<=0) return null;
  const a=FORT_PERCH,scale=Math.max(width/a.imageWidth,height/a.imageHeight);
  const imageWidth=a.imageWidth*scale,imageHeight=a.imageHeight*scale;
  // The crop follows the photo itself on window resize. Shift the vertical crop
  // only if needed to retain visually usable space above the actual wall.
  const heroSize=Math.min(180,Math.max(90,width*.14),Math.max(52,height*.30),width*.6,height*.6);
  const desiredX=clamp(a.x*scale+(width-imageWidth)/2,heroSize/2,width-heroSize/2);
  const desiredY=clamp(a.y*scale+(height-imageHeight)/2,heroSize*a.foot+4,height-8);
  const offsetX=clamp(desiredX-a.x*scale,Math.min(0,width-imageWidth),0);
  const offsetY=clamp(desiredY-a.y*scale,Math.min(0,height-imageHeight),0);
  return {scale,offsetX,offsetY,x:offsetX+a.x*scale,y:offsetY+a.y*scale,heroSize};
}
export function smallPerchTop(ledgeY,hit,size) {
 return ledgeY-(hit-size)/2-FORT_PERCH.foot*size;
}
