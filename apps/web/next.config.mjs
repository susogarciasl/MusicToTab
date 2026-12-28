import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const apiProxyTarget = process.env.API_PROXY_TARGET?.replace(/\/$/, "");

/** @type {import('next').NextConfig} */
const nextConfig = {
  reactStrictMode: true,
  // Permite validar builds en paralelo con un `next dev` activo sin compartir .next.
  distDir: process.env.NEXT_DIST_DIR || ".next",
  output: "standalone",
  outputFileTracingRoot: __dirname,
  // La melodía de una canción o un MP3 transportado pueden pasar de los 30 s que espera Next.
  experimental: { proxyTimeout: 300_000 },
  // En Azure, el navegador habla sólo con el origen de la web. Next reenvía la API en el
  // servidor, por lo que la cookie HttpOnly de sesión es de primera parte y no depende de que
  // el navegador permita cookies de terceros entre dos dominios azurewebsites.net.
  async rewrites() {
    if (!apiProxyTarget) return [];
    return [
      {
        source: "/api/:path*",
        destination: `${apiProxyTarget}/:path*`,
      },
    ];
  },
};

export default nextConfig;
