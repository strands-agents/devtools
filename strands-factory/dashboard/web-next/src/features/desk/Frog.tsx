import { useEffect, useRef } from "react";
import type { Look } from "./api";

export const colors: Record<string, string> = {
  Sprout: "#84be78",
  Lagoon: "#68b8bd",
  Iris: "#ab8bc9",
  Peach: "#dfa08a",
};
type Ball = [number, number, number, number, number, number, string];
const cache = new Map<string, HTMLCanvasElement>();

function pixelFrog(ctx: CanvasRenderingContext2D, look: Look) {
  const sprite = [
    "     XXX    XXX     ",
    "    XoooX  XoooX    ",
    "    Xo##XXXXo##X    ",
    "   Xoo##ooooo##oX   ",
    "  XooooooooooooooX  ",
    " XooooooooooooooooX ",
    " XooXooooooooooXooX ",
    " XoooXXXXXXXXXXoooX ",
    "  XXooooooooooooXX  ",
    "    XoollllllooX    ",
    "   XooolllllloooX   ",
    "  XoooollllllooooX  ",
    " XoXooolllllloooXoX ",
    " XooXoollllllooXooX ",
    "  XooXooooooooXooX  ",
    " XXXooXXooooXXooXXX ",
    "XoooooXXooooXXoooooX",
    " XXXXXX XXXX XXXXXX ",
  ];
  const palette: Record<string, string> = {
    X: "#2a4a38",
    o: colors[look.color] || colors.Sprout,
    l: "#dfebba",
    "#": "#17261b",
  };
  sprite.forEach((row, y) =>
    Array.from(row).forEach((v, x) => {
      if (palette[v]) {
        ctx.fillStyle = palette[v];
        ctx.fillRect(x + 2, y + 3, 1, 1);
      }
    }),
  );
  ctx.fillStyle = "#34413b";
  if (look.accessory === "glasses") {
    ctx.strokeStyle = "#2d3531";
    ctx.lineWidth = 1;
    ctx.strokeRect(6.5, 4.5, 4, 4);
    ctx.strokeRect(13.5, 4.5, 4, 4);
    ctx.fillRect(11, 6, 2, 1);
  }
  if (look.accessory === "headphones") {
    ctx.fillRect(4, 5, 2, 5);
    ctx.fillRect(18, 5, 2, 5);
    ctx.fillRect(5, 3, 14, 2);
  }
  if (look.accessory === "crown") {
    ctx.fillStyle = "#dcae51";
    ctx.fillRect(8, 3, 8, 2);
    for (const x of [8, 11, 15]) ctx.fillRect(x, 1, 1, 3);
  }
  if (look.accessory === "scarf") {
    ctx.fillStyle = "#ad604a";
    ctx.fillRect(7, 11, 10, 2);
    ctx.fillRect(14, 12, 2, 5);
  }
}
function portrait(look: Look, yaw: number, size: number) {
  const key = JSON.stringify([look, yaw, size]);
  if (cache.has(key)) return cache.get(key)!;
  const canvas = document.createElement("canvas");
  canvas.width = canvas.height = size;
  const ctx = canvas.getContext("2d")!;
  if (look.dimension === "2D") {
    pixelFrog(ctx, look);
    cache.set(key, canvas);
    return canvas;
  }
  const skin = colors[look.color] || colors.Sprout;
  const ink = "#232c26";
  const balls: Ball[] = [
    [0, 0.3, 0, 0.35, 0.45, 0.31, skin],
    [0, -0.2, 0.04, 0.52, 0.37, 0.37, skin],
  ];
  for (const side of [-1, 1]) {
    balls.push(
      [side * 0.31, -0.46, 0.06, 0.22, 0.23, 0.21, skin],
      [side * 0.31, -0.43, 0.255, 0.09, 0.12, 0.055, ink],
      [side * 0.27, -0.48, 0.293, 0.025, 0.032, 0.02, "#e4ecdc"],
      [side * 0.32, 0.28, 0.16, 0.112, 0.28, 0.14, skin],
      [side * 0.32, 0.54, 0.24, 0.14, 0.085, 0.15, skin],
      [side * 0.3, 0.55, -0.12, 0.22, 0.19, 0.22, skin],
      [side * 0.26, 0.69, 0.03, 0.22, 0.09, 0.2, skin],
    );
    for (let i = 0; i < 3; i++)
      balls.push([
        side * 0.33 + (i - 1) * 0.072,
        0.59,
        0.33,
        0.053,
        0.042,
        0.065,
        skin,
      ]);
  }
  for (let i = -6; i <= 6; i++)
    balls.push([
      i * 0.025,
      -0.105 - i * i * 0.00075,
      0.392 - i * i * 0.00061,
      0.021,
      0.01,
      0.012,
      ink,
    ]);
  const arc = (
    x: number,
    y: number,
    z: number,
    rx: number,
    ry: number,
    a: number,
    b: number,
    r: number,
    color: string,
  ) => {
    for (let i = 0; i <= 28; i++) {
      const t = a + ((b - a) * i) / 28;
      balls.push([
        x + rx * Math.cos(t),
        y + ry * Math.sin(t),
        z,
        r,
        r,
        r,
        color,
      ]);
    }
  };
  if (look.accessory === "glasses") {
    for (const s of [-1, 1])
      arc(s * 0.29, -0.43, 0.31, 0.145, 0.14, 0, 2 * Math.PI, 0.025, ink);
    balls.push([0, -0.43, 0.33, 0.18, 0.024, 0.024, ink]);
  } else if (look.accessory === "headphones") {
    arc(0, -0.29, -0.01, 0.54, 0.44, Math.PI, 2 * Math.PI, 0.038, ink);
    for (const s of [-1, 1])
      balls.push([s * 0.51, -0.23, 0, 0.091, 0.17, 0.145, ink]);
  } else if (look.accessory === "crown") {
    balls.push([0, -0.61, 0.02, 0.27, 0.063, 0.19, "#c99642"]);
    for (const x of [-0.2, 0, 0.2])
      balls.push([x, -0.68, 0.055, 0.06, 0.12, 0.05, "#e3b85b"]);
  } else if (look.accessory === "scarf") {
    balls.push(
      [0, 0.065, 0.04, 0.36, 0.073, 0.31, "#a85843"],
      [0.16, 0.25, 0.31, 0.073, 0.2, 0.043, "#b46552"],
    );
  }
  const image = ctx.createImageData(size, size),
    depth = new Float32Array(size * size).fill(-Infinity);
  const angle = (yaw * Math.PI) / 180,
    cs = Math.cos(angle),
    sn = Math.sin(angle),
    scale = size * 0.6;
  for (const [x, y, z, rx, ry, rz, hex] of balls) {
    const cx = size / 2 + (x * cs + z * sn) * scale,
      cy = size * 0.49 + (y - z * 0.055) * scale,
      cz = z * cs - x * sn;
    const width = Math.hypot(rx * cs, rz * sn),
      dz = Math.hypot(rz * cs, rx * sn),
      rgb = parseInt(hex.slice(1), 16);
    for (
      let j = Math.max(0, Math.floor(cy - ry * scale));
      j < Math.min(size, cy + ry * scale);
      j++
    ) {
      for (
        let i = Math.max(0, Math.floor(cx - width * scale));
        i < Math.min(size, cx + width * scale);
        i++
      ) {
        const nx = (i + 0.5 - cx) / (width * scale),
          ny = (j + 0.5 - cy) / (ry * scale),
          sq = 1 - nx * nx - ny * ny;
        if (sq <= 0) continue;
        const nz = Math.sqrt(sq),
          d = cz + nz * dz,
          k = j * size + i;
        if (d <= depth[k]) continue;
        depth[k] = d;
        const lit =
          0.61 + 0.46 * Math.max(0, -0.48 * nx - 0.68 * ny + 0.56 * nz);
        for (let c = 0; c < 3; c++)
          image.data[k * 4 + c] =
            ((rgb >> (16 - 8 * c)) & 255) * lit +
            13 * Math.pow(Math.max(0, -0.25 * nx - 0.5 * ny + 0.82 * nz), 10);
        image.data[k * 4 + 3] = 255;
      }
    }
  }
  ctx.putImageData(image, 0, 0);
  if (cache.size > 200) cache.clear();
  cache.set(key, canvas);
  return canvas;
}

export function Frog({
  look,
  size = 38,
  yaw = 0,
}: {
  look: Look;
  size?: number;
  yaw?: number;
}) {
  const ref = useRef<HTMLCanvasElement>(null);
  useEffect(() => {
    const ctx = ref.current?.getContext("2d");
    if (!ctx) return;
    const dim = look.dimension === "2D" ? 24 : Math.min(420, size * 2);
    const canvas = portrait(look, yaw, dim);
    ctx.clearRect(0, 0, size * 2, size * 2);
    ctx.imageSmoothingEnabled = look.dimension !== "2D";
    ctx.drawImage(canvas, 0, 0, size * 2, size * 2);
  }, [look, size, yaw]);
  return (
    <canvas
      aria-hidden="true"
      ref={ref}
      width={size * 2}
      height={size * 2}
      style={{ width: size, height: size }}
    />
  );
}
