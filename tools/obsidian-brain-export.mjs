#!/usr/bin/env node
/**
 * obsidian-brain-export.mjs
 * ------------------------------------------------------------------
 * Esporta l'intero "brain" della vault Obsidian (note manuali + _Auto/)
 * in un grafo 3D a galassie per l'app web/Android (`/universo`):
 *   1. Scrive `public/data/obsidian-universe.json` (fallback istantaneo/offline)
 *   2. Se presente `scripts/sa.json` + `firebase-admin`, aggiorna anche
 *      Firestore (`obsidian_universe/graph`) per sync live senza redeploy.
 *
 *   node tools/obsidian-brain-export.mjs
 * ------------------------------------------------------------------
 */

import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { createRequire } from "node:module";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const PROJECT_ROOT = path.resolve(__dirname, "..");
const OUT_FILE = path.join(PROJECT_ROOT, "public", "data", "obsidian-universe.json");
const require = createRequire(import.meta.url);

export function findVault() {
  try {
    const cfg = path.join(process.env.APPDATA || "", "obsidian", "obsidian.json");
    const vaults = Object.values(JSON.parse(fs.readFileSync(cfg, "utf8")).vaults || {})
      .filter((v) => v.path && fs.existsSync(v.path))
      .sort((a, b) => (b.open ? 1 : 0) - (a.open ? 1 : 0) || (b.ts || 0) - (a.ts || 0));
    if (vaults.length) return vaults[0].path;
  } catch { /* ignore */ }
  return path.join(process.env.USERPROFILE || "", "Documents", "Obsidian Vault");
}

const GALAXY_COLORS = {
  "Eroi & Party": "#a78bfa",
  "Sessioni": "#38bdf8",
  "NPC": "#34d399",
  "Luoghi & Atlante": "#f59e0b",
  "Incarichi & Quest": "#facc15",
  "Lore & Storia": "#f472b6",
  "Oggetti & Crafting": "#fb923c",
  "Mostri & Minacce": "#f87171",
  "Note del Mondo": "#94a3b8",
};
const EXTRA_PALETTE = ["#2dd4bf", "#c084fc", "#60a5fa", "#fb7185", "#a3e635", "#fbbf24"];

function classifyGalaxy(relPath) {
  const norm = relPath.replace(/\\/g, "/");
  const lower = norm.toLowerCase();
  if (lower.startsWith("_auto/sessioni")) return "Sessioni";
  if (lower.startsWith("_auto/npc")) return "NPC";
  if (lower.startsWith("_auto/luoghi")) return "Luoghi & Atlante";
  if (lower.startsWith("_auto/personaggi") || lower.startsWith("_auto/party")) return "Eroi & Party";
  if (lower.startsWith("_auto/incarichi")) return "Incarichi & Quest";

  const parts = norm.split("/");
  if (parts.length <= 1) return "Note del Mondo";
  const top = parts[0].replace(/^_+/, "").trim();
  const tl = top.toLowerCase();
  if (/npc|personagg|alleat|nemici/.test(tl)) return "NPC";
  if (/luogh|mapp|continent|citt|geograf|regn/.test(tl)) return "Luoghi & Atlante";
  if (/session|cronac|diari/.test(tl)) return "Sessioni";
  if (/quest|mission|incarich|gild/.test(tl)) return "Incarichi & Quest";
  if (/pg|eroi|party|giocator/.test(tl)) return "Eroi & Party";
  if (/oggett|craft|armi|armatur|tesor|pozion/.test(tl)) return "Oggetti & Crafting";
  if (/mostr|boss|bestiar|creatur/.test(tl)) return "Mostri & Minacce";
  if (/lore|stori|dei|relig|mit/.test(tl)) return "Lore & Storia";
  return top || "Note del Mondo";
}

function cleanExcerpt(md) {
  let s = md.replace(/^---[\s\S]*?---\s*/, "");
  s = s.replace(/```[\s\S]*?```/g, " ");
  s = s.replace(/!\[\[[^\]]+\]\]/g, "");
  s = s.replace(/\[\[([^\]|]+)\|([^\]]+)\]\]/g, "$2");
  s = s.replace(/\[\[([^\]]+)\]\]/g, "$1");
  s = s.replace(/^#+\s*/gm, "");
  s = s.replace(/[*_`>#~]/g, " ");
  s = s.replace(/\s+/g, " ").trim();
  return s.slice(0, 220);
}

function extractLinks(md) {
  const out = [];
  const re = /\[\[([^\]]+)\]\]/g;
  let m;
  while ((m = re.exec(md)) !== null) {
    let raw = m[1].split("|")[0].split("#")[0].trim();
    if (!raw || /\.(png|jpg|jpeg|webp|gif|pdf|mp3|mp4|svg)$/i.test(raw)) continue;
    out.push(raw);
  }
  return out;
}

export async function exportObsidianBrain({ vaultPath, uploadFirestore = true } = {}) {
  const vault = vaultPath || findVault();
  if (!fs.existsSync(vault)) {
    throw new Error(`Obsidian vault not found: ${vault}`);
  }

  const files = [];
  function walk(dir) {
    for (const ent of fs.readdirSync(dir, { withFileTypes: true })) {
      if (ent.name === ".obsidian" || ent.name === ".trash" || ent.name === ".git") continue;
      const fp = path.join(dir, ent.name);
      if (ent.isDirectory()) walk(fp);
      else if (ent.isFile() && ent.name.toLowerCase().endsWith(".md")) {
        files.push(fp);
      }
    }
  }
  walk(vault);

  const nodes = [];
  const byBaseLower = new Map();
  const byRelLower = new Map();
  const rawContents = [];

  for (const fp of files) {
    const rel = path.relative(vault, fp).replace(/\\/g, "/");
    const base = path.basename(fp, ".md");
    if (base === "_Indice") continue;
    let content = "";
    try { content = fs.readFileSync(fp, "utf8"); } catch { continue; }
    const galaxy = classifyGalaxy(rel);
    const idx = nodes.length;
    nodes.push({
      id: rel.slice(0, -3),
      t: base,
      g: galaxy,
      f: path.dirname(rel) === "." ? "" : path.dirname(rel),
      a: rel.startsWith("_Auto/") ? 1 : 0,
      ex: cleanExcerpt(content),
      deg: 0,
    });
    rawContents.push(content);
    const bl = base.toLowerCase();
    if (!byBaseLower.has(bl)) byBaseLower.set(bl, idx);
    byRelLower.set(rel.slice(0, -3).toLowerCase(), idx);
  }

  const edgeSet = new Set();
  const edges = [];
  for (let i = 0; i < nodes.length; i++) {
    const links = extractLinks(rawContents[i]);
    for (const rawTarget of links) {
      const tl = rawTarget.replace(/\\/g, "/").toLowerCase();
      const baseOnly = path.posix.basename(tl);
      const j = byRelLower.get(tl) ?? byBaseLower.get(tl) ?? byBaseLower.get(baseOnly);
      if (j === undefined || j === i) continue;
      const a = Math.min(i, j);
      const b = Math.max(i, j);
      const key = `${a}:${b}`;
      if (!edgeSet.has(key)) {
        edgeSet.add(key);
        edges.push([i, j]);
        nodes[i].deg++;
        nodes[j].deg++;
      }
    }
  }

  // Build galaxy metadata
  const galaxyCounts = {};
  for (const n of nodes) {
    galaxyCounts[n.g] = (galaxyCounts[n.g] || 0) + 1;
  }
  let extraIdx = 0;
  const galaxies = Object.entries(galaxyCounts)
    .sort((a, b) => b[1] - a[1])
    .map(([name, count]) => {
      const color = GALAXY_COLORS[name] || EXTRA_PALETTE[extraIdx++ % EXTRA_PALETTE.length];
      return { name, count, color };
    });

  const payload = {
    updatedAt: new Date().toISOString(),
    vaultName: path.basename(vault),
    stats: { nodes: nodes.length, edges: edges.length, galaxies: galaxies.length },
    galaxies,
    nodes,
    edges,
  };

  fs.mkdirSync(path.dirname(OUT_FILE), { recursive: true });
  fs.writeFileSync(OUT_FILE, JSON.stringify(payload), "utf8");
  const sizeKb = Math.round(fs.statSync(OUT_FILE).size / 1024);
  console.log(`🌌  Obsidian Brain exported: ${nodes.length} nodi, ${edges.length} collegamenti, ${galaxies.length} galassie (${sizeKb} KB) → ${path.relative(PROJECT_ROOT, OUT_FILE)}`);

  if (uploadFirestore) {
    try {
      const saPath = path.join(PROJECT_ROOT, "scripts", "sa.json");
      const admin = require(path.join(PROJECT_ROOT, "functions", "node_modules", "firebase-admin"));
      if (fs.existsSync(saPath)) {
        if (!admin.apps.length) {
          admin.initializeApp({ credential: admin.credential.cert(JSON.parse(fs.readFileSync(saPath, "utf8"))) });
        }
        const db = admin.firestore();
        // Firestore max doc size is 1 MiB; if payload > 850 KB, trim excerpts slightly for cloud doc
        let cloudPayload = payload;
        if (Buffer.byteLength(JSON.stringify(cloudPayload), "utf8") > 850000) {
          cloudPayload = {
            ...payload,
            nodes: payload.nodes.map((n) => ({ ...n, ex: (n.ex || "").slice(0, 100) })),
          };
        }
        await db.collection("obsidian_universe").doc("graph").set(cloudPayload);
        console.log("☁️   Obsidian Brain caricato su Firestore (obsidian_universe/graph).");
      }
    } catch (e) {
      console.warn(`⚠   Upload Firestore saltato: ${e.message}`);
    }
  }

  return payload;
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  exportObsidianBrain()
    .then(() => process.exit(0))
    .catch((e) => {
      console.error("✖ Errore export brain:", e);
      process.exit(1);
    });
}
