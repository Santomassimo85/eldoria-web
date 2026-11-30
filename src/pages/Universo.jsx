import { useEffect, useMemo, useRef, useState } from "react";
import * as THREE from "three";
import { OrbitControls } from "three/examples/jsm/controls/OrbitControls.js";
import { doc, onSnapshot } from "firebase/firestore";
import { db } from "../firebase";
import "./Universo.css";

const MAX_FLOATING_LABELS = 36;
const CURVE_SEGMENTS = 8;
const HI_CURVE_SEGMENTS = 20;

// High-contrast vivid signature colors so every Tab / galaxy is unmistakably distinct
const TAB_COLORS = [
  "#38bdf8", // cyan
  "#f472b6", // pink
  "#facc15", // gold
  "#a855f7", // violet
  "#34d399", // emerald
  "#fb7185", // rose
  "#60a5fa", // sapphire
  "#fb923c", // orange
  "#2dd4bf", // teal
  "#c084fc", // lavender
];

function hashSeed(str) {
  let h = 2166136261;
  for (let i = 0; i < str.length; i++) {
    h ^= str.charCodeAt(i);
    h = Math.imul(h, 16777619);
  }
  return (h >>> 0) / 4294967295;
}

function createStarShaderMaterial(pixelRatio) {
  return new THREE.ShaderMaterial({
    uniforms: {
      uTime: { value: 0 },
      uPixelRatio: { value: pixelRatio },
    },
    vertexShader: `
      attribute float aSize;
      attribute float aTwinkle;
      attribute vec3 aColor;
      varying vec3 vColor;
      varying float vTwinkle;
      uniform float uTime;
      uniform float uPixelRatio;

      void main() {
        vColor = aColor;
        vTwinkle = 0.9 + 0.1 * sin(uTime * 1.3 + aTwinkle * 6.2831);
        vec4 mvPosition = modelViewMatrix * vec4(position, 1.0);
        float dist = max(1.2, -mvPosition.z);
        gl_PointSize = clamp(aSize * uPixelRatio * (390.0 / dist), 5.0, 76.0);
        gl_Position = projectionMatrix * mvPosition;
      }
    `,
    fragmentShader: `
      varying vec3 vColor;
      varying float vTwinkle;

      void main() {
        vec2 uv = gl_PointCoord - vec2(0.5);
        float d = length(uv) * 2.0;
        if (d > 1.0) discard;

        // Crisp bright star orb + soft colorful corona
        float core = exp(-d * d * 8.5);
        float halo = pow(max(0.0, 1.0 - d), 2.1) * 0.72;
        float alpha = clamp((core + halo) * vTwinkle, 0.0, 1.0);
        vec3 col = mix(vColor, vec3(1.0, 0.99, 0.95), core * 0.58);
        gl_FragColor = vec4(col, alpha);
      }
    `,
    transparent: true,
    depthWrite: false,
    blending: THREE.AdditiveBlending,
  });
}

function createNebulaShaderMaterial(pixelRatio) {
  return new THREE.ShaderMaterial({
    uniforms: {
      uPixelRatio: { value: pixelRatio },
    },
    vertexShader: `
      attribute float aSize;
      attribute float aAlpha;
      attribute vec3 aColor;
      varying vec3 vColor;
      varying float vAlpha;
      uniform float uPixelRatio;

      void main() {
        vColor = aColor;
        vAlpha = aAlpha;
        vec4 mvPosition = modelViewMatrix * vec4(position, 1.0);
        float dist = max(1.5, -mvPosition.z);
        gl_PointSize = clamp(aSize * uPixelRatio * (220.0 / dist), 1.5, 48.0);
        gl_Position = projectionMatrix * mvPosition;
      }
    `,
    fragmentShader: `
      varying vec3 vColor;
      varying float vAlpha;

      void main() {
        vec2 uv = gl_PointCoord - vec2(0.5);
        float d = length(uv) * 2.0;
        if (d > 1.0) discard;
        float soft = pow(max(0.0, 1.0 - d), 2.6);
        gl_FragColor = vec4(vColor, soft * vAlpha);
      }
    `,
    transparent: true,
    depthWrite: false,
    blending: THREE.AdditiveBlending,
  });
}

function computeSpiralUniverse(data) {
  const galaxies = data.galaxies || [];
  const nodes = data.nodes || [];
  const galaxyCenters = new Map();
  const count = Math.max(1, galaxies.length);

  // Separate galaxies cleanly around a sweeping galactic ring so each Tab has its own colorful nebula
  galaxies.forEach((g, idx) => {
    const angle = (idx / count) * Math.PI * 2;
    const dist = count === 1 ? 0 : 148 + (idx % 2) * 34;
    const y = Math.sin(angle * 2.0) * 22;
    galaxyCenters.set(
      g.name,
      new THREE.Vector3(Math.cos(angle) * dist, y, Math.sin(angle) * dist),
    );
  });

  const galaxyColorMap = new Map(
    galaxies.map((g, idx) => [
      g.name,
      new THREE.Color(TAB_COLORS[idx % TAB_COLORS.length]),
    ]),
  );

  const positions = new Float32Array(nodes.length * 3);
  const nodeVecs = new Array(nodes.length);
  const nodeColors = new Array(nodes.length);
  const colorArray = new Float32Array(nodes.length * 3);
  const sizes = new Float32Array(nodes.length);
  const twinkles = new Float32Array(nodes.length);

  nodes.forEach((n, i) => {
    const center = galaxyCenters.get(n.g) || new THREE.Vector3(0, 0, 0);
    const s1 = hashSeed(n.id + "arm");
    const s2 = hashSeed(n.id + "rad");
    const s3 = hashSeed(n.id + "hei");
    const s4 = hashSeed(n.id + "hue");

    const deg = n.deg || 0;
    const degNorm = Math.min(1, deg / 26);
    const degFactor = Math.max(0.16, 1 - degNorm * 0.72);

    // 2-arm sweeping spiral inside each Tab galaxy
    const armIdx = i % 2;
    const baseRadius = (7 + Math.pow(s2, 0.72) * 64) * degFactor;
    const spiralTwist = baseRadius * 0.075 + armIdx * Math.PI + (s1 - 0.5) * 0.95;
    const spreadY = (s3 - 0.5) * 16 * (0.4 + degFactor * 0.6);

    const x = center.x + Math.cos(spiralTwist) * baseRadius;
    const y = center.y + spreadY;
    const z = center.z + Math.sin(spiralTwist) * baseRadius;

    positions[i * 3] = x;
    positions[i * 3 + 1] = y;
    positions[i * 3 + 2] = z;
    nodeVecs[i] = new THREE.Vector3(x, y, z);

    // Keep each Tab's color strong and recognizable, with subtle sparkle variation
    const baseCol = (galaxyColorMap.get(n.g) || new THREE.Color("#38bdf8")).clone();
    const hsl = {};
    baseCol.getHSL(hsl);
    const hueShift = (s4 - 0.5) * 0.06;
    const satBoost = Math.min(1, Math.max(0.75, hsl.s));
    const lightBoost = Math.min(0.82, Math.max(0.55, hsl.l + degNorm * 0.14));
    baseCol.setHSL((hsl.h + hueShift + 1) % 1, satBoost, lightBoost);

    nodeColors[i] = baseCol;
    colorArray[i * 3] = baseCol.r;
    colorArray[i * 3 + 1] = baseCol.g;
    colorArray[i * 3 + 2] = baseCol.b;

    // Larger, clearly visible stars
    sizes[i] = 4.5 + Math.min(11.0, Math.sqrt(deg + 1) * 1.7);
    twinkles[i] = s1;
  });

  return {
    positions,
    nodeVecs,
    nodeColors,
    colorArray,
    sizes,
    twinkles,
    galaxyCenters,
    galaxyColorMap,
  };
}

function buildCurvedEdgeGeometry(edges, nodeVecs, nodeColors, segments = CURVE_SEGMENTS, brightness = 0.22) {
  const totalSegs = edges.length * segments;
  const pos = new Float32Array(totalSegs * 6);
  const col = new Float32Array(totalSegs * 6);
  const mid = new THREE.Vector3();
  const dir = new THREE.Vector3();
  const perp = new THREE.Vector3();
  const pPrev = new THREE.Vector3();
  const pCurr = new THREE.Vector3();
  const cPrev = new THREE.Color();
  const cCurr = new THREE.Color();
  const up = new THREE.Vector3(0, 1, 0);

  let writeIdx = 0;

  for (let eIdx = 0; eIdx < edges.length; eIdx++) {
    const [a, b] = edges[eIdx];
    const va = nodeVecs[a];
    const vb = nodeVecs[b];
    if (!va || !vb) continue;

    const ca = nodeColors[a] || new THREE.Color("#38bdf8");
    const cb = nodeColors[b] || new THREE.Color("#a855f7");

    dir.subVectors(vb, va);
    const dist = dir.length();
    if (dist < 0.001) continue;

    perp.crossVectors(dir, up);
    if (perp.lengthSq() < 0.0001) perp.set(1, 0, 0);
    perp.normalize();

    const bendSign = eIdx % 2 === 0 ? 1 : -1;
    const arcHeight = Math.min(26, dist * 0.18);
    mid.addVectors(va, vb).multiplyScalar(0.5);
    mid.addScaledVector(perp, arcHeight * 0.55 * bendSign);
    mid.y += arcHeight * 0.35;

    for (let s = 0; s < segments; s++) {
      const t0 = s / segments;
      const t1 = (s + 1) / segments;

      const omt0 = 1 - t0;
      pPrev.set(
        omt0 * omt0 * va.x + 2 * omt0 * t0 * mid.x + t0 * t0 * vb.x,
        omt0 * omt0 * va.y + 2 * omt0 * t0 * mid.y + t0 * t0 * vb.y,
        omt0 * omt0 * va.z + 2 * omt0 * t0 * mid.z + t0 * t0 * vb.z,
      );

      const omt1 = 1 - t1;
      pCurr.set(
        omt1 * omt1 * va.x + 2 * omt1 * t1 * mid.x + t1 * t1 * vb.x,
        omt1 * omt1 * va.y + 2 * omt1 * t1 * mid.y + t1 * t1 * vb.y,
        omt1 * omt1 * va.z + 2 * omt1 * t1 * mid.z + t1 * t1 * vb.z,
      );

      const fade0 = 0.35 + 0.65 * Math.abs(t0 - 0.5) * 2;
      const fade1 = 0.35 + 0.65 * Math.abs(t1 - 0.5) * 2;
      cPrev.copy(ca).lerp(cb, t0).multiplyScalar(brightness * fade0);
      cCurr.copy(ca).lerp(cb, t1).multiplyScalar(brightness * fade1);

      const base = writeIdx * 6;
      pos[base] = pPrev.x;
      pos[base + 1] = pPrev.y;
      pos[base + 2] = pPrev.z;
      pos[base + 3] = pCurr.x;
      pos[base + 4] = pCurr.y;
      pos[base + 5] = pCurr.z;

      col[base] = cPrev.r;
      col[base + 1] = cPrev.g;
      col[base + 2] = cPrev.b;
      col[base + 3] = cCurr.r;
      col[base + 4] = cCurr.g;
      col[base + 5] = cCurr.b;

      writeIdx++;
    }
  }

  const geo = new THREE.BufferGeometry();
  geo.setAttribute("position", new THREE.BufferAttribute(pos.subarray(0, writeIdx * 6), 3));
  geo.setAttribute("color", new THREE.BufferAttribute(col.subarray(0, writeIdx * 6), 3));
  return geo;
}

export default function Universo() {
  const mountRef = useRef(null);
  const sceneCtxRef = useRef(null);
  const labelElsRef = useRef([]);
  const galaxyLabelElsRef = useRef([]);

  const [graphData, setGraphData] = useState(null);
  const [loading, setLoading] = useState(true);
  const [activeGalaxy, setActiveGalaxy] = useState("ALL");
  const [selectedIdx, setSelectedIdx] = useState(null);
  const [hoveredIdx, setHoveredIdx] = useState(null);
  const [query, setQuery] = useState("");
  const [searchOpen, setSearchOpen] = useState(false);
  const [showLabels, setShowLabels] = useState(true);
  // "local" = gentle intra-galaxy threads only (clean galaxy look), "all" = all edges, "off" = none
  const [linksMode, setLinksMode] = useState("local");

  const showLabelsRef = useRef(showLabels);
  const selectedIdxRef = useRef(selectedIdx);
  const hoveredIdxRef = useRef(hoveredIdx);
  showLabelsRef.current = showLabels;
  selectedIdxRef.current = selectedIdx;
  hoveredIdxRef.current = hoveredIdx;

  // Load live from Firestore `obsidian_universe/graph` with instant fallback to static JSON
  useEffect(() => {
    let settled = false;
    fetch("/data/obsidian-universe.json")
      .then((r) => (r.ok ? r.json() : null))
      .then((d) => {
        if (d && !settled) {
          setGraphData(d);
          setLoading(false);
        }
      })
      .catch(() => {});

    const unsub = onSnapshot(
      doc(db, "obsidian_universe", "graph"),
      (snap) => {
        if (snap.exists()) {
          settled = true;
          setGraphData(snap.data());
          setLoading(false);
        }
      },
      () => setLoading(false),
    );
    return () => unsub();
  }, []);

  // Build adjacency map for fast neighbor lookup
  const adjMap = useMemo(() => {
    if (!graphData) return new Map();
    const m = new Map();
    for (const [a, b] of graphData.edges || []) {
      if (!m.has(a)) m.set(a, []);
      if (!m.has(b)) m.set(b, []);
      m.get(a).push(b);
      m.get(b).push(a);
    }
    return m;
  }, [graphData]);

  // Map galaxy name -> signature TAB_COLORS hex
  const galaxyDisplayColors = useMemo(() => {
    const m = new Map();
    (graphData?.galaxies || []).forEach((g, idx) => {
      m.set(g.name, TAB_COLORS[idx % TAB_COLORS.length]);
    });
    return m;
  }, [graphData]);

  // Search results
  const searchResults = useMemo(() => {
    const q = query.trim().toLowerCase();
    if (!q || !graphData?.nodes) return [];
    const out = [];
    for (let i = 0; i < graphData.nodes.length; i++) {
      if (graphData.nodes[i].t.toLowerCase().includes(q)) {
        out.push({ idx: i, node: graphData.nodes[i] });
        if (out.length >= 18) break;
      }
    }
    return out;
  }, [query, graphData]);

  // Initialize Three.js 3D Galaxy
  useEffect(() => {
    const container = mountRef.current;
    if (!container || !graphData) return;

    const width = container.clientWidth || window.innerWidth;
    const height = container.clientHeight || window.innerHeight - 60;
    const pixelRatio = Math.min(window.devicePixelRatio || 1, 2);

    const scene = new THREE.Scene();
    scene.fog = new THREE.FogExp2(0x030510, 0.00042);

    const camera = new THREE.PerspectiveCamera(54, width / height, 0.1, 4000);
    camera.position.set(0, 185, 360);

    const renderer = new THREE.WebGLRenderer({
      antialias: true,
      alpha: true,
      powerPreference: "high-performance",
    });
    renderer.setSize(width, height);
    renderer.setPixelRatio(pixelRatio);
    container.innerHTML = "";
    container.appendChild(renderer.domElement);

    const controls = new OrbitControls(camera, renderer.domElement);
    controls.enableDamping = true;
    controls.dampingFactor = 0.07;
    controls.enablePan = true;
    controls.screenSpacePanning = true;
    controls.zoomToCursor = true;
    controls.panSpeed = 1.05;
    controls.rotateSpeed = 0.78;
    controls.zoomSpeed = 1.5;
    controls.minDistance = 0.8;
    controls.maxDistance = 1600;

    // 1. Galaxy Geometry & Colorful Nebula Dust Clouds
    const {
      positions,
      nodeVecs,
      nodeColors,
      colorArray,
      sizes,
      twinkles,
      galaxyCenters,
      galaxyColorMap,
    } = computeSpiralUniverse(graphData);

    const galaxies = graphData.galaxies || [];
    const nodes = graphData.nodes || [];
    const nebulaCount = 6500;
    const nebPos = new Float32Array(nebulaCount * 3);
    const nebCol = new Float32Array(nebulaCount * 3);
    const nebSize = new Float32Array(nebulaCount);
    const nebAlpha = new Float32Array(nebulaCount);
    const tmpCol = new THREE.Color();

    for (let i = 0; i < nebulaCount; i++) {
      if (i < 5000 && galaxies.length > 0) {
        const g = galaxies[i % galaxies.length];
        const center = galaxyCenters.get(g.name) || new THREE.Vector3();
        const arm = i % 2;
        const r = 3 + Math.pow(Math.random(), 0.8) * 78;
        const angle = r * 0.075 + arm * Math.PI + (Math.random() - 0.5) * 1.15;
        nebPos[i * 3] = center.x + Math.cos(angle) * r;
        nebPos[i * 3 + 1] = center.y + (Math.random() - 0.5) * (18 - r * 0.1);
        nebPos[i * 3 + 2] = center.z + Math.sin(angle) * r;

        const base = galaxyColorMap.get(g.name) || new THREE.Color("#38bdf8");
        tmpCol.copy(base).offsetHSL((Math.random() - 0.5) * 0.05, 0.08, (Math.random() - 0.4) * 0.12);
        nebCol[i * 3] = tmpCol.r;
        nebCol[i * 3 + 1] = tmpCol.g;
        nebCol[i * 3 + 2] = tmpCol.b;

        const isGlowCloud = i % 9 === 0;
        nebSize[i] = isGlowCloud ? 7.5 + Math.random() * 10.0 : 1.0 + Math.random() * 1.8;
        nebAlpha[i] = isGlowCloud ? 0.065 + Math.random() * 0.07 : 0.18 + Math.random() * 0.25;
      } else {
        // Distant deep-space background stars
        const r = 380 + Math.random() * 1200;
        const theta = Math.random() * Math.PI * 2;
        const phi = Math.acos(2 * Math.random() - 1);
        nebPos[i * 3] = r * Math.sin(phi) * Math.cos(theta);
        nebPos[i * 3 + 1] = r * Math.cos(phi) * 0.65;
        nebPos[i * 3 + 2] = r * Math.sin(phi) * Math.sin(theta);

        tmpCol.set(TAB_COLORS[i % TAB_COLORS.length]).lerp(new THREE.Color("#ffffff"), 0.55);
        nebCol[i * 3] = tmpCol.r;
        nebCol[i * 3 + 1] = tmpCol.g;
        nebCol[i * 3 + 2] = tmpCol.b;
        nebSize[i] = 1.0 + Math.random() * 2.0;
        nebAlpha[i] = 0.2 + Math.random() * 0.35;
      }
    }

    const nebGeo = new THREE.BufferGeometry();
    nebGeo.setAttribute("position", new THREE.BufferAttribute(nebPos, 3));
    nebGeo.setAttribute("aColor", new THREE.BufferAttribute(nebCol, 3));
    nebGeo.setAttribute("aSize", new THREE.BufferAttribute(nebSize, 1));
    nebGeo.setAttribute("aAlpha", new THREE.BufferAttribute(nebAlpha, 1));
    const nebMat = createNebulaShaderMaterial(pixelRatio);
    scene.add(new THREE.Points(nebGeo, nebMat));

    // 2. Large, Bright, Zoomable Obsidian Note Stars
    const ptsGeo = new THREE.BufferGeometry();
    ptsGeo.setAttribute("position", new THREE.BufferAttribute(positions, 3));
    ptsGeo.setAttribute("aColor", new THREE.BufferAttribute(colorArray, 3));
    ptsGeo.setAttribute("aSize", new THREE.BufferAttribute(sizes, 1));
    ptsGeo.setAttribute("aTwinkle", new THREE.BufferAttribute(twinkles, 1));

    const ptsMat = createStarShaderMaterial(pixelRatio);
    scene.add(new THREE.Points(ptsGeo, ptsMat));

    // 3. Soft Non-Aggressive Curved Lines (Local vs All)
    const edges = graphData.edges || [];
    const localEdges = edges.filter(([a, b]) => nodes[a]?.g === nodes[b]?.g);

    const localLineGeo = buildCurvedEdgeGeometry(localEdges, nodeVecs, nodeColors, CURVE_SEGMENTS, 0.16);
    const localLineMat = new THREE.LineBasicMaterial({
      vertexColors: true,
      transparent: true,
      opacity: 0.24,
      blending: THREE.AdditiveBlending,
      depthWrite: false,
    });
    const localLines = new THREE.LineSegments(localLineGeo, localLineMat);
    scene.add(localLines);

    const allLineGeo = buildCurvedEdgeGeometry(edges, nodeVecs, nodeColors, CURVE_SEGMENTS, 0.14);
    const allLineMat = new THREE.LineBasicMaterial({
      vertexColors: true,
      transparent: true,
      opacity: 0.2,
      blending: THREE.AdditiveBlending,
      depthWrite: false,
    });
    const allLines = new THREE.LineSegments(allLineGeo, allLineMat);
    allLines.visible = false;
    scene.add(allLines);

    // 4. Selection & Hover Rings + Highlighted Smooth Curves
    const beaconGeo = new THREE.RingGeometry(1.4, 2.0, 48);
    const beaconMat = new THREE.MeshBasicMaterial({
      color: 0xfacc15,
      side: THREE.DoubleSide,
      transparent: true,
      opacity: 0.95,
    });
    const beacon = new THREE.Mesh(beaconGeo, beaconMat);
    beacon.visible = false;
    scene.add(beacon);

    const hoverRingGeo = new THREE.RingGeometry(1.1, 1.55, 32);
    const hoverRingMat = new THREE.MeshBasicMaterial({
      color: 0xffffff,
      side: THREE.DoubleSide,
      transparent: true,
      opacity: 0.85,
    });
    const hoverRing = new THREE.Mesh(hoverRingGeo, hoverRingMat);
    hoverRing.visible = false;
    scene.add(hoverRing);

    const hiLineGeo = new THREE.BufferGeometry();
    const hiLineMat = new THREE.LineBasicMaterial({
      vertexColors: true,
      transparent: true,
      opacity: 0.92,
      blending: THREE.AdditiveBlending,
      depthWrite: false,
    });
    scene.add(new THREE.LineSegments(hiLineGeo, hiLineMat));

    // Smooth camera fly-to helper
    let flyState = null;
    function flyTo(targetVec, offsetVec = new THREE.Vector3(0, 12, 28)) {
      flyState = {
        startPos: camera.position.clone(),
        endPos: targetVec.clone().add(offsetVec),
        startTarget: controls.target.clone(),
        endTarget: targetVec.clone(),
        t: 0,
      };
    }

    function zoomBy(factor) {
      flyState = null;
      const offset = camera.position.clone().sub(controls.target);
      const nextLen = THREE.MathUtils.clamp(
        offset.length() * factor,
        controls.minDistance,
        controls.maxDistance,
      );
      offset.setLength(nextLen);
      camera.position.copy(controls.target).add(offset);
      controls.update();
    }

    sceneCtxRef.current = {
      flyTo,
      zoomBy,
      galaxyCenters,
      nodeVecs,
      nodeColors,
      beacon,
      hoverRing,
      hiLineGeo,
      localLines,
      allLines,
      camera,
      controls,
    };

    // Screen-space nearest-star picking (100% accurate click & hover at any zoom)
    const pickProj = new THREE.Vector3();
    function pickStarAtClient(clientX, clientY) {
      const rect = renderer.domElement.getBoundingClientRect();
      const px = clientX - rect.left;
      const py = clientY - rect.top;
      const w = rect.width;
      const h = rect.height;

      let bestIdx = null;
      let bestScore = Infinity;
      const maxRadiusPx = 22;

      for (let i = 0; i < nodeVecs.length; i++) {
        pickProj.copy(nodeVecs[i]).project(camera);
        if (pickProj.z < -1 || pickProj.z > 1) continue;
        const sx = (pickProj.x * 0.5 + 0.5) * w;
        const sy = (-pickProj.y * 0.5 + 0.5) * h;
        const distPx = Math.hypot(sx - px, sy - py);
        if (distPx <= maxRadiusPx) {
          // Prefer closest to pointer, with slight tie-breaker toward camera depth
          const score = distPx + pickProj.z * 2.5;
          if (score < bestScore) {
            bestScore = score;
            bestIdx = i;
          }
        }
      }
      return bestIdx;
    }

    let downPt = { x: 0, y: 0 };
    const onDown = (e) => {
      downPt = { x: e.clientX, y: e.clientY };
      flyState = null;
    };

    const onUp = (e) => {
      if (e.button !== 0) return;
      const moved = Math.hypot(e.clientX - downPt.x, e.clientY - downPt.y);
      if (moved > 5) return;
      const hitIdx = pickStarAtClient(e.clientX, e.clientY);
      if (hitIdx !== null) {
        setSelectedIdx(hitIdx);
      }
    };

    const onDblClick = (e) => {
      const hitIdx = pickStarAtClient(e.clientX, e.clientY);
      if (hitIdx !== null) {
        setSelectedIdx(hitIdx);
        const v = nodeVecs[hitIdx];
        if (v) flyTo(v, new THREE.Vector3(0, 4, 10));
      }
    };

    let lastHover = 0;
    const onMove = (e) => {
      const now = performance.now();
      if (now - lastHover < 36) return;
      lastHover = now;
      const hitIdx = pickStarAtClient(e.clientX, e.clientY);
      renderer.domElement.style.cursor = hitIdx !== null ? "pointer" : "grab";
      if (hitIdx !== hoveredIdxRef.current) {
        setHoveredIdx(hitIdx);
      }
      if (hitIdx !== null && nodeVecs[hitIdx]) {
        hoverRing.position.copy(nodeVecs[hitIdx]);
        const d = camera.position.distanceTo(nodeVecs[hitIdx]);
        hoverRing.scale.setScalar(Math.max(0.6, d * 0.02));
        hoverRing.visible = true;
      } else {
        hoverRing.visible = false;
      }
    };

    renderer.domElement.addEventListener("pointerdown", onDown);
    renderer.domElement.addEventListener("pointerup", onUp);
    renderer.domElement.addEventListener("dblclick", onDblClick);
    renderer.domElement.addEventListener("pointermove", onMove);

    const onResize = () => {
      if (!container) return;
      const w = container.clientWidth || window.innerWidth;
      const h = container.clientHeight || window.innerHeight - 60;
      camera.aspect = w / h;
      camera.updateProjectionMatrix();
      renderer.setSize(w, h);
    };
    window.addEventListener("resize", onResize);

    const rankedIndices = nodes
      .map((n, idx) => ({ idx, deg: n.deg || 0 }))
      .sort((a, b) => b.deg - a.deg)
      .map((x) => x.idx);

    const projVec = new THREE.Vector3();
    const clock = new THREE.Clock();
    let rafId = 0;

    const updateProjectedLabels = () => {
      const w = container.clientWidth || window.innerWidth;
      const h = container.clientHeight || window.innerHeight - 60;

      galaxies.forEach((g, gi) => {
        const el = galaxyLabelElsRef.current[gi];
        if (!el) return;
        const cPos = galaxyCenters.get(g.name);
        if (!cPos || !showLabelsRef.current) {
          el.style.opacity = "0";
          return;
        }
        projVec.set(cPos.x, cPos.y + 22, cPos.z).project(camera);
        if (projVec.z < -1 || projVec.z > 1) {
          el.style.opacity = "0";
          return;
        }
        const sx = (projVec.x * 0.5 + 0.5) * w;
        const sy = (-projVec.y * 0.5 + 0.5) * h;
        const camToGal = camera.position.distanceTo(cPos);
        el.style.opacity = camToGal < 46 ? "0.3" : "0.95";
        el.style.transform = `translate3d(${sx}px, ${sy}px, 0) translate(-50%, -50%)`;
      });

      const labelEls = labelElsRef.current;
      if (!showLabelsRef.current) {
        for (let k = 0; k < MAX_FLOATING_LABELS; k++) {
          if (labelEls[k]) labelEls[k].style.opacity = "0";
        }
        return;
      }

      const camDist = camera.position.distanceTo(controls.target);
      const showRadius = Math.max(45, camDist * 0.92);
      const chosen = [];
      const seen = new Set();

      const tryPush = (idx, priority) => {
        if (idx === null || idx === undefined || seen.has(idx)) return;
        const v = nodeVecs[idx];
        if (!v) return;
        const dCam = camera.position.distanceTo(v);
        if (!priority && dCam > showRadius) return;
        projVec.copy(v).project(camera);
        if (projVec.z < -1 || projVec.z > 1) return;
        const sx = (projVec.x * 0.5 + 0.5) * w;
        const sy = (-projVec.y * 0.5 + 0.5) * h;
        if (sx < 28 || sx > w - 28 || sy < 72 || sy > h - 28) return;
        seen.add(idx);
        chosen.push({ idx, sx, sy, dCam, priority });
      };

      tryPush(selectedIdxRef.current, true);
      tryPush(hoveredIdxRef.current, true);

      if (camDist < 130) {
        const nearby = [];
        for (let i = 0; i < nodeVecs.length; i++) {
          const d = controls.target.distanceToSquared(nodeVecs[i]);
          if (d < showRadius * showRadius) {
            nearby.push({ idx: i, d, deg: nodes[i]?.deg || 0 });
          }
        }
        nearby.sort((a, b) => a.d - b.d * 0.85 - b.deg * 16);
        for (let i = 0; i < nearby.length && chosen.length < MAX_FLOATING_LABELS; i++) {
          tryPush(nearby[i].idx, false);
        }
      } else {
        for (let i = 0; i < rankedIndices.length && chosen.length < 16; i++) {
          tryPush(rankedIndices[i], false);
        }
      }

      for (let k = 0; k < MAX_FLOATING_LABELS; k++) {
        const el = labelEls[k];
        if (!el) continue;
        const item = chosen[k];
        if (!item) {
          el.style.opacity = "0";
          el.style.pointerEvents = "none";
          continue;
        }
        const n = nodes[item.idx];
        el.textContent = n.t;
        el.dataset.idx = String(item.idx);
        el.classList.toggle("is-selected", item.idx === selectedIdxRef.current);
        el.classList.toggle("is-hover", item.idx === hoveredIdxRef.current);
        const fade = item.priority ? 1 : THREE.MathUtils.clamp(1.15 - item.dCam / (showRadius * 1.15), 0.42, 0.96);
        el.style.opacity = String(fade);
        el.style.pointerEvents = "auto";
        el.style.transform = `translate3d(${item.sx}px, ${item.sy - 14}px, 0) translate(-50%, -100%)`;
      }
    };

    const animate = () => {
      rafId = requestAnimationFrame(animate);
      ptsMat.uniforms.uTime.value = clock.getElapsedTime();

      if (flyState) {
        flyState.t = Math.min(1, flyState.t + 0.05);
        const ease = 1 - Math.pow(1 - flyState.t, 3);
        camera.position.lerpVectors(flyState.startPos, flyState.endPos, ease);
        controls.target.lerpVectors(flyState.startTarget, flyState.endTarget, ease);
        if (flyState.t >= 1) flyState = null;
      }

      if (beacon.visible) {
        beacon.lookAt(camera.position);
        const d = camera.position.distanceTo(beacon.position);
        const baseScale = Math.max(0.7, d * 0.024);
        beacon.scale.setScalar(baseScale * (1 + Math.sin(clock.elapsedTime * 3.2) * 0.1));
      }
      if (hoverRing.visible) hoverRing.lookAt(camera.position);

      controls.update();
      renderer.render(scene, camera);
      updateProjectedLabels();
    };
    animate();

    return () => {
      cancelAnimationFrame(rafId);
      window.removeEventListener("resize", onResize);
      renderer.domElement.removeEventListener("pointerdown", onDown);
      renderer.domElement.removeEventListener("pointerup", onUp);
      renderer.domElement.removeEventListener("dblclick", onDblClick);
      renderer.domElement.removeEventListener("pointermove", onMove);
      controls.dispose();
      renderer.dispose();
      ptsGeo.dispose();
      ptsMat.dispose();
      nebGeo.dispose();
      nebMat.dispose();
      localLineGeo.dispose();
      localLineMat.dispose();
      allLineGeo.dispose();
      allLineMat.dispose();
      hiLineGeo.dispose();
      hiLineMat.dispose();
    };
  }, [graphData]);

  // Toggle background constellation curves ("local" | "all" | "off")
  useEffect(() => {
    const ctx = sceneCtxRef.current;
    if (!ctx) return;
    if (ctx.localLines) ctx.localLines.visible = linksMode === "local";
    if (ctx.allLines) ctx.allLines.visible = linksMode === "all";
  }, [linksMode]);

  // Update highlight beacon & smooth curved constellation arcs when selectedIdx changes
  useEffect(() => {
    const ctx = sceneCtxRef.current;
    if (!ctx || !graphData) return;
    if (selectedIdx === null || !ctx.nodeVecs[selectedIdx]) {
      ctx.beacon.visible = false;
      ctx.hiLineGeo.setAttribute("position", new THREE.BufferAttribute(new Float32Array(0), 3));
      ctx.hiLineGeo.setAttribute("color", new THREE.BufferAttribute(new Float32Array(0), 3));
      return;
    }

    const v = ctx.nodeVecs[selectedIdx];
    ctx.beacon.position.copy(v);
    ctx.beacon.visible = true;

    // Frame smoothly without jumping away if user is already zoomed in close
    const curDist = ctx.camera.position.distanceTo(v);
    const desiredDist = Math.min(Math.max(curDist, 10), 42);
    const dir = ctx.camera.position.clone().sub(v);
    if (dir.lengthSq() < 0.01) dir.set(0, 0.35, 1);
    dir.normalize().multiplyScalar(desiredDist);
    ctx.flyTo(v, dir);

    const neighbors = adjMap.get(selectedIdx) || [];
    const hiEdges = neighbors.map((nb) => [selectedIdx, nb]);
    const gold = new THREE.Color("#fde047");
    const hiColors = ctx.nodeColors.map((c, idx) => (idx === selectedIdx ? gold : c));
    const curvedHi = buildCurvedEdgeGeometry(hiEdges, ctx.nodeVecs, hiColors, HI_CURVE_SEGMENTS, 0.92);

    ctx.hiLineGeo.setAttribute("position", curvedHi.getAttribute("position"));
    ctx.hiLineGeo.setAttribute("color", curvedHi.getAttribute("color"));
    ctx.hiLineGeo.computeBoundingSphere();
  }, [selectedIdx, adjMap, graphData]);

  function focusGalaxy(name) {
    setActiveGalaxy(name);
    const ctx = sceneCtxRef.current;
    if (!ctx) return;
    if (name === "ALL") {
      ctx.flyTo(new THREE.Vector3(0, 0, 0), new THREE.Vector3(0, 185, 360));
      return;
    }
    const center = ctx.galaxyCenters.get(name);
    if (center) {
      ctx.flyTo(center, new THREE.Vector3(0, 42, 92));
    }
  }

  function cycleLinksMode() {
    setLinksMode((m) => (m === "local" ? "all" : m === "all" ? "off" : "local"));
  }

  const linksLabel =
    linksMode === "local" ? "Legami: Galassia" : linksMode === "all" ? "Legami: Tutti" : "Legami: Off";

  const selectedNode = selectedIdx !== null ? graphData?.nodes?.[selectedIdx] : null;
  const selectedNeighbors = selectedIdx !== null ? (adjMap.get(selectedIdx) || []) : [];

  return (
    <div className="universo-page">
      {loading && <div className="universo-loading">Caricamento Universo di Eldoria...</div>}
      <div ref={mountRef} className="universo-canvas" />

      {/* Projected 2D readable labels layer */}
      <div className="universo-labels-layer">
        {(graphData?.galaxies || []).map((g, gi) => {
          const galCol = galaxyDisplayColors.get(g.name) || g.color || "#38bdf8";
          return (
            <button
              key={g.name}
              ref={(el) => { galaxyLabelElsRef.current[gi] = el; }}
              className="universo-galaxy-tag"
              style={{ "--gal-color": galCol }}
              onClick={() => focusGalaxy(g.name)}
            >
              <span className="universo-dot" style={{ background: galCol }} />
              {g.name}
              <span className="universo-gal-count">{g.count}</span>
            </button>
          );
        })}

        {Array.from({ length: MAX_FLOATING_LABELS }).map((_, k) => (
          <button
            key={k}
            ref={(el) => { labelElsRef.current[k] = el; }}
            className="universo-star-tag"
            onClick={(e) => {
              const idx = Number(e.currentTarget.dataset.idx);
              if (!Number.isNaN(idx)) setSelectedIdx(idx);
            }}
          />
        ))}
      </div>

      <div className="universo-hud-top">
        <div className="universo-bar">
          <div className="universo-title-pill">
            <span>🌌 Universo Obsidian</span>
            {graphData?.stats && (
              <span style={{ color: "#94a3b8", fontWeight: 600 }}>
                {graphData.stats.nodes} stelle · {graphData.stats.edges} legami
              </span>
            )}
          </div>

          <div className="universo-search-wrap">
            <input
              className="universo-search"
              placeholder="Cerca stella, PG, NPC, luogo..."
              value={query}
              onChange={(e) => { setQuery(e.target.value); setSearchOpen(true); }}
              onFocus={() => setSearchOpen(true)}
            />
            {searchOpen && searchResults.length > 0 && (
              <div className="universo-search-drop">
                {searchResults.map(({ idx, node }) => (
                  <button
                    key={node.id}
                    className="universo-search-item"
                    onClick={() => {
                      setSelectedIdx(idx);
                      setSearchOpen(false);
                      setQuery(node.t);
                    }}
                  >
                    <span style={{ fontWeight: 700 }}>{node.t}</span>
                    <span style={{ fontSize: "11px", color: "#94a3b8" }}>{node.g}</span>
                  </button>
                ))}
              </div>
            )}
          </div>

          <button
            className={`universo-reset-btn${showLabels ? " on" : ""}`}
            onClick={() => setShowLabels((v) => !v)}
            title="Mostra/nascondi nomi stelle"
          >
            Nomi
          </button>
          <button
            className={`universo-reset-btn${linksMode !== "off" ? " on" : ""}`}
            onClick={cycleLinksMode}
            title="Cambia visualizzazione legami"
          >
            {linksLabel}
          </button>
          <button className="universo-reset-btn" onClick={() => { setSelectedIdx(null); focusGalaxy("ALL"); }}>
            Vista Totale
          </button>
        </div>

        {graphData?.galaxies && (
          <div className="universo-galaxies">
            <button className={`universo-chip${activeGalaxy === "ALL" ? " on" : ""}`} onClick={() => focusGalaxy("ALL")}>
              Tutte ({graphData.stats?.nodes || 0})
            </button>
            {graphData.galaxies.map((g) => {
              const galCol = galaxyDisplayColors.get(g.name) || g.color;
              return (
                <button
                  key={g.name}
                  className={`universo-chip${activeGalaxy === g.name ? " on" : ""}`}
                  onClick={() => focusGalaxy(g.name)}
                >
                  <span className="universo-dot" style={{ background: galCol }} />
                  {g.name} ({g.count})
                </button>
              );
            })}
          </div>
        )}
      </div>

      {/* Bottom-left zoom & navigation controls */}
      <div className="universo-zoom-controls">
        <button className="universo-zoom-btn" onClick={() => sceneCtxRef.current?.zoomBy(0.62)} title="Zoom avanti">
          +
        </button>
        <button className="universo-zoom-btn" onClick={() => sceneCtxRef.current?.zoomBy(1.5)} title="Zoom indietro">
          −
        </button>
        <div className="universo-hint">
          Rotella per zoom sul cursore · Click seleziona · Doppio click avvicina
        </div>
      </div>

      {selectedNode && (
        <div className="universo-inspector">
          <div className="universo-ins-head">
            <div>
              <div
                style={{
                  fontSize: "11px",
                  fontWeight: 700,
                  color: galaxyDisplayColors.get(selectedNode.g) || "#facc15",
                  marginBottom: 2,
                }}
              >
                {selectedNode.g}{selectedNode.f ? ` · ${selectedNode.f}` : ""}
              </div>
              <div className="universo-ins-title">{selectedNode.t}</div>
            </div>
            <div style={{ display: "flex", gap: 6 }}>
              <button
                className="universo-ins-close"
                title="Avvicinati molto"
                onClick={() => {
                  const v = sceneCtxRef.current?.nodeVecs?.[selectedIdx];
                  if (v) sceneCtxRef.current?.flyTo(v, new THREE.Vector3(0, 3.5, 9));
                }}
              >
                ⊕
              </button>
              <button className="universo-ins-close" onClick={() => setSelectedIdx(null)}>✕</button>
            </div>
          </div>

          {selectedNode.ex && (
            <div className="universo-ins-excerpt">{selectedNode.ex}</div>
          )}

          <div>
            <div style={{ fontSize: "11px", fontWeight: 700, color: "#94a3b8", marginBottom: 6 }}>
              Collegamenti ({selectedNeighbors.length})
            </div>
            <div className="universo-links-wrap">
              {selectedNeighbors.slice(0, 24).map((nbIdx) => {
                const nb = graphData.nodes[nbIdx];
                if (!nb) return null;
                return (
                  <button key={nb.id} className="universo-link-pill" onClick={() => setSelectedIdx(nbIdx)}>
                    {nb.t}
                  </button>
                );
              })}
              {selectedNeighbors.length === 0 && (
                <span style={{ fontSize: "11.5px", color: "#64748b" }}>Stella isolata</span>
              )}
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
