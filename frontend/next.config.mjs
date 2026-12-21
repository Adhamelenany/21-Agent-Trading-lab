/** Proxies /api/* to the Python backend (default http://localhost:8000). */
const nextConfig = {
  async rewrites() {
    const dest = process.env.API_URL || "http://localhost:8000";
    return [{ source: "/api/:path*", destination: `${dest}/api/:path*` }];
  },
};

export default nextConfig;
