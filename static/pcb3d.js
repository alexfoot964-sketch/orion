
import * as THREE from '/assets/three.module.js';
import {OrbitControls} from '/assets/OrbitControls.js';

// ── Renderer ────────────────────────────────────────────────────
const renderer = new THREE.WebGLRenderer({antialias:true, alpha:false});
renderer.setPixelRatio(Math.min(devicePixelRatio,2));
renderer.setSize(innerWidth,innerHeight);
renderer.shadowMap.enabled = true;
renderer.shadowMap.type = THREE.PCFSoftShadowMap;
renderer.toneMapping = THREE.ACESFilmicToneMapping;
renderer.toneMappingExposure = 1.3;
renderer.outputColorSpace = THREE.SRGBColorSpace;
document.body.prepend(renderer.domElement);

const scene = new THREE.Scene();
scene.background = new THREE.Color(0x0a0f0a);
scene.fog = new THREE.FogExp2(0x0a0f0a, 0.004);

const camera = new THREE.PerspectiveCamera(38, innerWidth/innerHeight, 0.1, 2000);
camera.position.set(60, 60, 100);

const controls = new OrbitControls(camera, renderer.domElement);
controls.enableDamping = true; controls.dampingFactor = 0.06;
controls.target.set(60, 0, 19);
controls.minDistance = 10; controls.maxDistance = 400;

window.addEventListener('resize', ()=>{
  camera.aspect=innerWidth/innerHeight; camera.updateProjectionMatrix();
  renderer.setSize(innerWidth,innerHeight);
});

// ── Lights ──────────────────────────────────────────────────────
const amb = new THREE.AmbientLight(0x334433,1.8); scene.add(amb);

const sun = new THREE.DirectionalLight(0xffeedd,3.5);
sun.position.set(80,120,60);
sun.castShadow=true;
sun.shadow.mapSize.set(2048,2048);
sun.shadow.camera.left=-100; sun.shadow.camera.right=160;
sun.shadow.camera.top=60; sun.shadow.camera.bottom=-20;
sun.shadow.bias=-0.001;
scene.add(sun);

const fill = new THREE.DirectionalLight(0x2255ff,0.5);
fill.position.set(-60,40,-40); scene.add(fill);

const rim = new THREE.DirectionalLight(0x00ff88,0.3);
rim.position.set(60,-30,-80); scene.add(rim);

// ── Materials ───────────────────────────────────────────────────
const MAT = {
  pcb: new THREE.MeshPhysicalMaterial({
    color:0x135213, metalness:0.0, roughness:0.45,
    clearcoat:0.6, clearcoatRoughness:0.3,
    sheen:0.2, sheenColor:new THREE.Color(0x003300)
  }),
  pcb_edge: new THREE.MeshStandardMaterial({color:0xc8a060, roughness:0.7}),
  copper_pad: new THREE.MeshStandardMaterial({color:0xc8a040, metalness:0.9, roughness:0.2}),
  ic_body: new THREE.MeshPhysicalMaterial({
    color:0x111111, metalness:0.0, roughness:0.6,
    clearcoat:0.4, clearcoatRoughness:0.5
  }),
  ic_lead: new THREE.MeshStandardMaterial({color:0xc0c0c0, metalness:0.95, roughness:0.1}),
  cap_elec_body: new THREE.MeshStandardMaterial({color:0x222255, metalness:0.1, roughness:0.5}),
  cap_elec_top: new THREE.MeshStandardMaterial({color:0x888899, metalness:0.8, roughness:0.15}),
  cap_smd: new THREE.MeshStandardMaterial({color:0xd4c89a, metalness:0.0, roughness:0.6}),
  res_smd: new THREE.MeshStandardMaterial({color:0x8b7355, metalness:0.0, roughness:0.7}),
  usbc: new THREE.MeshPhysicalMaterial({color:0xd0d0d0, metalness:0.9, roughness:0.1, clearcoat:1.0}),
  btn_base: new THREE.MeshStandardMaterial({color:0x111111, roughness:0.5}),
  btn_cap: new THREE.MeshStandardMaterial({color:0x222222, roughness:0.4, metalness:0.1}),
  jst_body: new THREE.MeshStandardMaterial({color:0xeeeeee, roughness:0.7}),
  jst_pin: new THREE.MeshStandardMaterial({color:0xd4a840, metalness:0.9, roughness:0.2}),
  esp32: new THREE.MeshPhysicalMaterial({color:0x111111, roughness:0.5, clearcoat:0.3}),
  esp32_antenna: new THREE.MeshStandardMaterial({color:0x333333, roughness:0.3, metalness:0.2}),
  polyfuse: new THREE.MeshStandardMaterial({color:0xffcc00, roughness:0.6}),
  diode: new THREE.MeshStandardMaterial({color:0x1a1a1a, roughness:0.5}),
  diode_stripe: new THREE.MeshStandardMaterial({color:0xcccccc, roughness:0.4}),
  tvs: new THREE.MeshStandardMaterial({color:0x222222, roughness:0.5}),
  ferrite: new THREE.MeshStandardMaterial({color:0x333333, roughness:0.6}),
  sot23: new THREE.MeshPhysicalMaterial({color:0x111111, roughness:0.55}),
  testpoint: new THREE.MeshStandardMaterial({color:0xc89020, metalness:0.9, roughness:0.1}),
  module_body: new THREE.MeshPhysicalMaterial({color:0x0d0d0d, roughness:0.45, clearcoat:0.5}),
  module_smd: new THREE.MeshStandardMaterial({color:0x555555, roughness:0.3, metalness:0.3}),
};

// ── PCB Board ───────────────────────────────────────────────────
const brd = new THREE.Group();
// FR4 substrate layers (edge color)
const edgeGeo = new THREE.BoxGeometry(120.4,1.6,38.4);
const edge = new THREE.Mesh(edgeGeo, MAT.pcb_edge);
edge.position.set(60,0,19); brd.add(edge);
// Solder mask top
const topGeo = new THREE.BoxGeometry(119.6,0.05,37.6);
const top = new THREE.Mesh(topGeo, MAT.pcb);
top.position.set(60,0.82,19); brd.add(top);
// Solder mask bottom
const bot = new THREE.Mesh(topGeo, MAT.pcb);
bot.position.set(60,-0.82,19); brd.add(bot);
// FR4 core
const coreGeo = new THREE.BoxGeometry(120,1.5,38);
const core = new THREE.Mesh(coreGeo, new THREE.MeshStandardMaterial({color:0x556b2f,roughness:0.8}));
core.position.set(60,0,19); brd.add(core);
// Shadow receiver
top.receiveShadow=true; core.receiveShadow=true;
// Mounting holes
for(const [hx,hy] of [[2,2],[2,36],[118,2],[118,36]]){
  const hg = new THREE.CylinderGeometry(1.6,1.6,2,16);
  const h = new THREE.Mesh(hg, new THREE.MeshStandardMaterial({color:0x0a0f0a}));
  h.position.set(hx,0,hy); h.rotation.x=Math.PI/2; brd.add(h);
}
scene.add(brd);

// Ground plane + grid
const gplane = new THREE.Mesh(
  new THREE.PlaneGeometry(500,500),
  new THREE.MeshStandardMaterial({color:0x050a05, roughness:1.0})
);
gplane.rotation.x=-Math.PI/2; gplane.position.y=-2; gplane.receiveShadow=true;
scene.add(gplane);
const grid = new THREE.GridHelper(400,80,0x1a2c1a,0x0f1a0f);
grid.position.set(60,-1.9,19); scene.add(grid);

// ── Component factory ───────────────────────────────────────────
const clickables = [];

function addComp(group){ scene.add(group); }

function mesh(geo,mat,x,y,z,rx=0,ry=0,rz=0){
  const m=new THREE.Mesh(geo,mat);
  m.position.set(x,y,z);
  m.rotation.set(rx,ry,rz);
  m.castShadow=true; m.receiveShadow=true;
  return m;
}

function makePad(cx,cy,w,h){ // copper pad on PCB surface
  const g=new THREE.BoxGeometry(w,0.04,h);
  const m=new THREE.Mesh(g,MAT.copper_pad);
  m.position.set(cx,0.83,cy);
  brd.add(m);
}

function makeIC(cx,cy, bw,bh,bht, leads_x,leads_y, label, data){
  const g=new THREE.Group();
  // IC body
  const body=mesh(new THREE.BoxGeometry(bw,bht,bh), MAT.ic_body, cx,0.8+bht/2,cy);
  body.userData=data; g.add(body); clickables.push(body);
  // Leads on long sides
  const lw=0.3,lh=0.5,ld=0.15;
  for(let i=0;i<leads_x;i++){
    const px=cx-bw/2+0.5+i*(bw-1)/(Math.max(leads_x-1,1));
    for(const side of [-1,1]){
      const l=mesh(new THREE.BoxGeometry(lw,lh,ld),MAT.ic_lead,px,0.8+lh/2,cy+side*(bh/2+ld/2));
      g.add(l);
    }
  }
  for(let i=0;i<leads_y;i++){
    const pz=cy-bh/2+0.5+i*(bh-1)/(Math.max(leads_y-1,1));
    for(const side of [-1,1]){
      const l=mesh(new THREE.BoxGeometry(ld,lh,lw),MAT.ic_lead,cx+side*(bw/2+ld/2),0.8+lh/2,pz);
      g.add(l);
    }
  }
  // Top marking dot
  const dot=mesh(new THREE.SphereGeometry(0.3,8,8),new THREE.MeshStandardMaterial({color:0xffffff,roughness:0.5}),cx-bw/2+0.8,0.8+bht+0.01,cy-bh/2+0.8);
  g.add(dot);
  addComp(g);
}

function makeCapElec(cx,cy, r,h, label, data){
  const g=new THREE.Group();
  // Body
  const body=mesh(new THREE.CylinderGeometry(r,r,h,24),MAT.cap_elec_body,cx,0.8+h/2,cy);
  body.userData=data; g.add(body); clickables.push(body);
  // Top cap aluminum
  const top=mesh(new THREE.CylinderGeometry(r-0.3,r-0.3,0.3,24),MAT.cap_elec_top,cx,0.8+h+0.15,cy);
  g.add(top);
  // Mark stripe
  const mark=mesh(new THREE.BoxGeometry(0.15,h+0.1,r*2),new THREE.MeshStandardMaterial({color:0xffffff,roughness:0.5}),cx+r-0.2,0.8+h/2,cy);
  g.add(mark);
  addComp(g);
}

function makeCap0805(cx,cy, data){
  const g=new THREE.Group();
  const body=mesh(new THREE.BoxGeometry(2.0,0.8,1.25),MAT.cap_smd,cx,0.8+0.4,cy);
  body.userData=data; g.add(body); clickables.push(body);
  // End caps
  for(const side of [-1,1]){
    const cap=mesh(new THREE.BoxGeometry(0.4,0.85,1.3),MAT.ic_lead,cx+side*0.9,0.8+0.425,cy);
    g.add(cap);
  }
  addComp(g);
}

function makeRes0805(cx,cy, data){
  const g=new THREE.Group();
  const body=mesh(new THREE.BoxGeometry(2.0,0.55,1.25),MAT.res_smd,cx,0.8+0.275,cy);
  body.userData=data; g.add(body); clickables.push(body);
  for(const side of [-1,1]){
    const cap=mesh(new THREE.BoxGeometry(0.35,0.58,1.3),MAT.ic_lead,cx+side*0.9,0.8+0.29,cy);
    g.add(cap);
  }
  addComp(g);
}

function makeUSBC(cx,cy, data){
  const g=new THREE.Group();
  // Shell
  const shell=mesh(new THREE.BoxGeometry(9,3.5,8),MAT.usbc,cx,0.8+1.75,cy);
  shell.userData=data; g.add(shell); clickables.push(shell);
  // Port opening (dark rect at front)
  const port=mesh(new THREE.BoxGeometry(8.8,2.5,0.1),new THREE.MeshStandardMaterial({color:0x111111}),cx,0.8+2.0,cy-4.05);
  g.add(port);
  // Mounting tabs
  for(const side of [-1,1]){
    const tab=mesh(new THREE.BoxGeometry(2,1.5,3),MAT.ic_lead,cx+side*5,0.8+0.75,cy+1);
    g.add(tab);
  }
  addComp(g);
}

function makeButton(cx,cy, data){
  const g=new THREE.Group();
  const base=mesh(new THREE.BoxGeometry(3.5,1.8,2.9),MAT.btn_base,cx,0.8+0.9,cy);
  base.userData=data; g.add(base); clickables.push(base);
  // Dome cap
  const cap=mesh(new THREE.SphereGeometry(1.1,16,8,0,Math.PI*2,0,Math.PI/2),MAT.btn_cap,cx,0.8+1.8,cy);
  g.add(cap);
  // Leads
  for(const [px,pz] of [[-1.5,-1.1],[1.5,-1.1],[-1.5,1.1],[1.5,1.1]]){
    const lead=mesh(new THREE.BoxGeometry(0.5,0.4,0.5),MAT.ic_lead,cx+px,0.8+0.2,cy+pz);
    g.add(lead);
  }
  addComp(g);
}

function makeJST(cx,cy,pins, data){
  const g=new THREE.Group();
  const bw=pins*2.0+1.0;
  const body=mesh(new THREE.BoxGeometry(bw,4.0,5.5),MAT.jst_body,cx,0.8+2.0,cy);
  body.userData=data; g.add(body); clickables.push(body);
  // Opening
  const opening=mesh(new THREE.BoxGeometry(bw-0.6,2.5,0.2),new THREE.MeshStandardMaterial({color:0x222222}),cx,0.8+2.5,cy-2.75);
  g.add(opening);
  // Pins
  for(let i=0;i<pins;i++){
    const px=cx-(pins-1)*1.0+i*2.0;
    const pin=mesh(new THREE.BoxGeometry(0.5,0.8,5.5),MAT.jst_pin,px,0.8+0.4,cy);
    g.add(pin);
  }
  addComp(g);
}

function makeSOT23(cx,cy, data){
  const g=new THREE.Group();
  const body=mesh(new THREE.BoxGeometry(2.9,1.1,1.6),MAT.sot23,cx,0.8+0.55,cy);
  body.userData=data; g.add(body); clickables.push(body);
  // 3 leads
  const ldx=[-0.85,0.85], ldz=[-0.65,0.65];
  for(const lx of ldx){
    const l=mesh(new THREE.BoxGeometry(0.5,0.4,0.25),MAT.ic_lead,cx+lx,0.8+0.2,cy+1.0);
    g.add(l);
  }
  const l=mesh(new THREE.BoxGeometry(0.5,0.4,0.25),MAT.ic_lead,cx,0.8+0.2,cy-1.0);
  g.add(l);
  addComp(g);
}

function makeTestPoint(cx,cy, data){
  const g=new THREE.Group();
  const body=mesh(new THREE.CylinderGeometry(0.75,0.75,0.5,12),MAT.testpoint,cx,0.8+0.25,cy);
  body.userData=data; g.add(body); clickables.push(body);
  const pin=mesh(new THREE.CylinderGeometry(0.25,0.25,1.5,8),MAT.ic_lead,cx,0.8+1.25,cy);
  g.add(pin);
  addComp(g);
}

function makePolyfuse(cx,cy, data){
  const g=new THREE.Group();
  const body=mesh(new THREE.BoxGeometry(5.0,1.5,3.0),MAT.polyfuse,cx,0.8+0.75,cy);
  body.userData=data; g.add(body); clickables.push(body);
  for(const side of [-1,1]){
    const cap=mesh(new THREE.BoxGeometry(0.5,1.6,3.1),MAT.ic_lead,cx+side*2.7,0.8+0.8,cy);
    g.add(cap);
  }
  addComp(g);
}

function makeDiodeSMA(cx,cy, data){
  const g=new THREE.Group();
  const body=mesh(new THREE.BoxGeometry(4.5,1.5,2.5),MAT.diode,cx,0.8+0.75,cy);
  body.userData=data; g.add(body); clickables.push(body);
  // Cathode stripe
  const stripe=mesh(new THREE.BoxGeometry(0.6,1.6,2.6),new THREE.MeshStandardMaterial({color:0xdddddd}),cx+1.8,0.8+0.8,cy);
  g.add(stripe);
  for(const side of [-1,1]){
    const cap=mesh(new THREE.BoxGeometry(0.4,1.55,2.6),MAT.ic_lead,cx+side*2.25,0.8+0.775,cy);
    g.add(cap);
  }
  addComp(g);
}

function makeDiodeSMB(cx,cy, data){
  const g=new THREE.Group();
  const body=mesh(new THREE.BoxGeometry(4.8,2.0,3.5),MAT.tvs,cx,0.8+1.0,cy);
  body.userData=data; g.add(body); clickables.push(body);
  const stripe=mesh(new THREE.BoxGeometry(0.6,2.1,3.6),new THREE.MeshStandardMaterial({color:0xdddddd}),cx+2.0,0.8+1.05,cy);
  g.add(stripe);
  for(const side of [-1,1]){
    const cap=mesh(new THREE.BoxGeometry(0.45,2.05,3.6),MAT.ic_lead,cx+side*2.4,0.8+1.025,cy);
    g.add(cap);
  }
  addComp(g);
}

function makeFerrite0805(cx,cy, data){
  const g=new THREE.Group();
  const body=mesh(new THREE.BoxGeometry(2.0,0.8,1.25),MAT.ferrite,cx,0.8+0.4,cy);
  body.userData=data; g.add(body); clickables.push(body);
  for(const side of [-1,1]){
    const cap=mesh(new THREE.BoxGeometry(0.35,0.82,1.28),MAT.ic_lead,cx+side*0.9,0.8+0.41,cy);
    g.add(cap);
  }
  addComp(g);
}

function makeESP32(cx,cy, data){
  const g=new THREE.Group();
  // Module body
  const body=mesh(new THREE.BoxGeometry(27,4.5,27),MAT.esp32,cx,0.8+2.25,cy);
  body.userData=data; g.add(body); clickables.push(body);
  // Antenna cutout area (lighter)
  const ant=mesh(new THREE.BoxGeometry(5,0.5,10),MAT.esp32_antenna,cx-11,0.8+4.5+0.25,cy);
  g.add(ant);
  // Metal shield
  const shield=mesh(new THREE.BoxGeometry(18,4.2,22),new THREE.MeshPhysicalMaterial({color:0xaaaaaa,metalness:0.9,roughness:0.1,clearcoat:0.8}),cx+2,0.8+2.1,cy);
  g.add(shield);
  // Castellated holes / pins (both sides)
  for(let i=0;i<12;i++){
    const pz=cy-11+i*2.0;
    const l=mesh(new THREE.BoxGeometry(1.5,0.5,0.6),MAT.ic_lead,cx-13.5,0.8+0.25,pz);
    g.add(l);
  }
  for(let i=0;i<4;i++){
    const pz=cy-11+i*2.0+7;
    const l=mesh(new THREE.BoxGeometry(1.5,0.5,0.6),MAT.ic_lead,cx+13.5,0.8+0.25,pz);
    g.add(l);
  }
  // LED indicators
  const led=mesh(new THREE.SphereGeometry(0.4,8,8),new THREE.MeshStandardMaterial({color:0x00ff00,emissive:new THREE.Color(0x00ff00),emissiveIntensity:0.5}),cx+10,0.8+4.51,cy+10);
  g.add(led);
  addComp(g);
}

function makeModule(cx,cy, w,h,ht, subcomps, data){
  const g=new THREE.Group();
  const body=mesh(new THREE.BoxGeometry(w,ht,h),MAT.module_body,cx,0.8+ht/2,cy);
  body.userData=data; g.add(body); clickables.push(body);
  // Sub-components on top
  for(const [sx,sz,sw,sh,sht] of subcomps){
    const s=mesh(new THREE.BoxGeometry(sw,sht,sh),MAT.module_smd,cx+sx,0.8+ht+sht/2,cy+sz);
    g.add(s);
  }
  addComp(g);
}

// ── Place all components ─────────────────────────────────────────
// Data for each component
const D = {
  J1:  {ref:'J1',  name:'USB-C GCT USB4135-GF-A', zone:'power',  v:'5V',   i:'2000mA', p:10.0, note:'IP67 certifié, waterproof'},
  U2:  {ref:'U2',  name:'TP4056 Chargeur LiPo',   zone:'power',  v:'4.2V', i:'1000mA', p:2.0,  note:'Charge C/2 = 1A sur 2000mAh'},
  U1:  {ref:'U1',  name:'ESP32-S3-DevKitC-1 Mini',zone:'mcu',    v:'3.3V', i:'250mA',  p:12.0, note:'WiFi+BLE5, 34 GPIO, 4MB/2MB'},
  U3:  {ref:'U3',  name:'DRV8833 Dual H-Bridge',  zone:'haptic', v:'3.7V', i:'3000mA', p:3.0,  note:'1.5A/canal, LRA+ERM'},
  U4:  {ref:'U4',  name:'MAX98357A I2S Ampli',    zone:'audio',  v:'5V',   i:'1000mA', p:5.0,  note:'5W voice coil, I2S'},
  U5:  {ref:'U5',  name:'MT3608 Boost 3.7→5V',   zone:'power',  v:'5V',   i:'600mA',  p:1.5,  note:'⚠ 600mA max — limite charge'},
  Q1:  {ref:'Q1',  name:'AO3401A P-MOSFET SOT-23',zone:'power',  v:'gate', i:'4000mA', p:0.5,  note:'Power latch logiciel'},
  F1:  {ref:'F1',  name:'Bourns MF-R200 Polyfuse',zone:'power',  v:'VBAT', i:'2000mA', p:0.5,  note:'⚠ Trip à 2A — risque sous charge'},
  D1:  {ref:'D1',  name:'SS14 Schottky SMA',      zone:'power',  v:'40V',  i:'1000mA', p:0.3,  note:'Protection inverse VBAT'},
  D2:  {ref:'D2',  name:'SMBJ5.0A TVS SMB',       zone:'power',  v:'5.0V', i:'clamp',  p:0.5,  note:'Protection ESD'},
  FB1: {ref:'FB1', name:'Murata BLM18 600Ω Ferrite',zone:'power',v:'5V',  i:'1500mA', p:0.5,  note:'Filtre EMI audio 100MHz'},
  SW1: {ref:'SW1', name:'Alps SKHHBA010 Intensité+',zone:'ui',   v:'3.3V', i:'1mA',    p:0.5,  note:'260gf, debounce 100nF'},
  SW2: {ref:'SW2', name:'Alps SKHHBA010 Power',   zone:'ui',     v:'gate', i:'1mA',    p:0.5,  note:'Latch 3s → power off'},
  SW3: {ref:'SW3', name:'Alps SKHHBA010 Intensité-',zone:'ui',   v:'3.3V', i:'1mA',    p:0.5,  note:'260gf, debounce 100nF'},
  C1:  {ref:'C1',  name:'Condo 1000µF 10V Élec.',  zone:'power', v:'5V',   i:'bulk',   p:0.8,  note:'Bulk cap MT3608 sortie'},
  C2:  {ref:'C2',  name:'Condo 220µF 10V Élec.',   zone:'power', v:'VBAT', i:'bulk',   p:0.5,  note:'Bulk cap VBAT'},
  BT1: {ref:'BT1', name:'JST-PH LiPo 2000mAh',    zone:'connector',v:'3.7V',i:'2000mA',p:8.0, note:'804050, connecteur 2mm'},
  LS1: {ref:'LS1', name:'JST-PH Voice Coil',       zone:'connector',v:'5V', i:'1000mA', p:0.0, note:'→ Dayton DAEX25SHF-4 4Ω 5W'},
  M1:  {ref:'M1',  name:'JST-PH LRA Vybronics',   zone:'connector',v:'3.7V',i:'200mA', p:0.0,  note:'→ VG0832012 200Hz résonance'},
  M2:  {ref:'M2',  name:'JST-PH ERM Coreless',    zone:'connector',v:'3.7V',i:'300mA', p:0.0,  note:'→ ERM 10mm médical 50-150Hz'},
  TP1: {ref:'TP1', name:'Test Point VBAT',         zone:'debug',  v:'3.7V', i:'—',      p:0.0,  note:''},
  TP2: {ref:'TP2', name:'Test Point 5V',           zone:'debug',  v:'5V',   i:'—',      p:0.0,  note:''},
  TP3: {ref:'TP3', name:'Test Point GND',          zone:'debug',  v:'0V',   i:'—',      p:0.0,  note:''},
};
// Generic passive
function passData(ref,type,val){return {ref,name:`${type} ${val} 0805`,zone:'passive',v:'—',i:'—',p:0.02,note:''};}

// ── Place components ─────────────────────────────────────────────

// J1 — USB-C (rotated 90°)
makeUSBC(3, 19, D.J1);
makePad(-1,19,1.5,2); makePad(7,19,1.5,2);

// U2 — TP4056 module (17×11mm)
makeModule(15,19, 17,11,2.5, [[-3,2,5,3,0.8],[3,-2,4,3,0.8],[0,0,6,2,0.6]], D.U2);

// F1 — Polyfuse
makePolyfuse(22,10, D.F1);
// D1 — Schottky SMA
makeDiodeSMA(22,25, D.D1);
// D2 — TVS SMB
makeDiodeSMB(27,19, D.D2);
// C2 — 220µF electrolytic
makeCapElec(27,8, 3,8, 'C2', passData('C2','Condo','220µF'));

// U1 — ESP32-S3 (center 52,19)
makeESP32(52,19, D.U1);

// Q1 — SOT-23 MOSFET
makeSOT23(33,10, D.Q1);

// Resistor network (power latch area)
for(const [ref,cx,cy] of [['R11',33,14],['R12',36,14],['R10',33,6],['R9',36,6]])
  makeRes0805(cx,cy, passData(ref,'Résistance','100k'));

// U5 — MT3608 boost module (11×12mm)
makeModule(38,30, 11,12,2.5, [[0,2,4,3,0.8],[-2,-2,3,2.5,0.9],[2,-2,3,2.5,0.5]], D.U5);

// FB1 — Ferrite bead 0805
makeFerrite0805(44,30, D.FB1);

// C1 — 1000µF bulk cap (big electrolytic)
makeCapElec(50,32, 5,12.5, 'C1', passData('C1','Condo','1000µF'));

// C3 — 10µF 0805
makeCap0805(47,27, passData('C3','Condo','10µF'));

// Test points
makeTestPoint(30,2, D.TP1);
makeTestPoint(50,2, D.TP2);
makeTestPoint(40,2, D.TP3);

// SW1, SW2, SW3 — tactile buttons
makeButton(60,35, D.SW1);
makeButton(70,35, D.SW2);
makeButton(80,35, D.SW3);

// Pull-up resistors for switches
for(const [ref,cx,cy] of [['R5',60,28],['R6',70,28],['R7',80,28]])
  makeRes0805(cx,cy, passData(ref,'Résistance','10k'));

// Bypass caps
for(const [ref,cx,cy] of [['C5',60,24],['C6',70,24],['C7',80,24]])
  makeCap0805(cx,cy, passData(ref,'Condo','100nF'));

// U3 — DRV8833 WSON10 (tiny IC 5×5mm with small pitch)
makeIC(88,12, 5,5,1.0, 5,5, 'U3', D.U3);

// U4 — MAX98357A breakout (14×10mm)
makeModule(88,28, 14,10,2.0, [[2,1,5,4,0.7],[-3,-2,4,3,0.7],[3,-3,3,2.5,0.5]], D.U4);

// C4 — bypass cap audio
makeCap0805(93,28, passData('C4','Condo','10µF'));

// C8, C9 bypass
makeCap0805(88,6, passData('C8','Condo','100nF'));
makeCap0805(88,34, passData('C9','Condo','100nF'));

// Resistors near DRV8833/MAX
for(const [ref,cx,cy] of [
  ['R1',83,10],['R2',83,13],['R3',83,16],['R4',83,19],
  ['R8',83,22],['R13',93,33],['R14',65,10],['R15',65,14]
]) makeRes0805(cx,cy, passData(ref,'Résistance','10k'));

// JST connectors (edge — cable exit)
makeJST(116,8,2,  D.BT1);
makeJST(116,16,2, D.LS1);
makeJST(116,24,2, D.M1);
makeJST(116,32,2, D.M2);

// Copper pads for JST connectors
for(const y of [8,16,24,32]){
  makePad(115,y-1,1.5,1.5);
  makePad(115,y+1,1.5,1.5);
}

// ── Raycaster / interactions ─────────────────────────────────────
const ray = new THREE.Raycaster();
const mouse = new THREE.Vector2();
let selMesh = null;
const infoEl = document.getElementById('info');
const infoName = document.getElementById('info-name');
const infoSpecs = document.getElementById('info-specs');

function showInfo(data){
  if(!data){infoEl.style.display='none';return;}
  infoEl.style.display='block';
  infoName.textContent = data.ref+' — '+data.name;
  const rows=[
    ['Zone',data.zone],['Tension',data.v||'—'],
    ['Courant',data.i||'—'],['Prix','$'+(data.p||0).toFixed(2)],
  ];
  if(data.note) rows.push(['Note',data.note]);
  infoSpecs.innerHTML=rows.map(([k,v])=>`<span class="k">${k}</span><span class="v">${v}</span>`).join('');
}

renderer.domElement.addEventListener('pointermove', e=>{
  mouse.x=e.clientX/innerWidth*2-1;
  mouse.y=-e.clientY/innerHeight*2+1;
});

renderer.domElement.addEventListener('click', e=>{
  mouse.x=e.clientX/innerWidth*2-1;
  mouse.y=-e.clientY/innerHeight*2+1;
  ray.setFromCamera(mouse,camera);
  const hits=ray.intersectObjects(clickables);
  if(selMesh){selMesh.material.emissive?.set(0,0,0); selMesh.material.emissiveIntensity=0;}
  if(hits.length){
    autoRot=false;
    selMesh=hits[0].object;
    selMesh.material.emissive=new THREE.Color(0x00ff88);
    selMesh.material.emissiveIntensity=0.4;
    showInfo(selMesh.userData);
  } else {
    selMesh=null; showInfo(null);
  }
});

// ── View presets ─────────────────────────────────────────────────
let autoRot=true;

window.setView=function(v){
  autoRot=false;
  const tgt=controls.target;
  let pos, target;
  if(v==='iso')   {pos=[60,60,100];     target=[60,0,19];}
  else if(v==='top')   {pos=[60,150,19];target=[60,0,19];}
  else if(v==='front') {pos=[60,10,-60];target=[60,5,19];}
  else if(v==='power') {pos=[15,40,60]; target=[15,0,19];}
  else if(v==='mcu')   {pos=[52,35,70]; target=[52,0,19];}
  else if(v==='haptic'){pos=[88,35,60]; target=[88,0,19];}
  // Smooth transition
  const from={x:camera.position.x,y:camera.position.y,z:camera.position.z};
  const to={x:pos[0],y:pos[1],z:pos[2]};
  const toT={x:target[0],y:target[1],z:target[2]};
  let t=0;
  const anim=()=>{
    t+=0.04; if(t>1)t=1;
    const e=1-(1-t)*(1-t)*(1-t);
    camera.position.set(from.x+(to.x-from.x)*e, from.y+(to.y-from.y)*e, from.z+(to.z-from.z)*e);
    controls.target.set(toT.x,toT.y,toT.z);
    controls.update();
    if(t<1)requestAnimationFrame(anim);
  };
  anim();
};

// X-Ray toggle
let xray=false;
window.toggleXray=function(){
  xray=!xray;
  scene.traverse(obj=>{
    if(obj.isMesh && obj!==top && obj!==bot && obj!==core && obj!==edge){
      obj.material.transparent=xray;
      obj.material.opacity=xray?0.35:1.0;
    }
  });
};

// ── Animate ─────────────────────────────────────────────────────
controls.addEventListener('start',()=>{autoRot=false;});
let t=0;
(function animate(){
  requestAnimationFrame(animate);
  if(autoRot){
    t+=0.004;
    camera.position.x=60+Math.sin(t)*100;
    camera.position.z=19+Math.cos(t)*100;
    camera.position.y=60+Math.sin(t*0.3)*15;
    camera.lookAt(60,5,19);
  }
  controls.update();
  renderer.render(scene,camera);
})();
