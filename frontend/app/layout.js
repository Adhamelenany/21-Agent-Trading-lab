import "./globals.css";

export const metadata = {
  title: "Quantitative Engine - 21 Agents",
  description: "Quantitative trading lab: 21 analytical & executive agents",
};

export default function RootLayout({ children }) {
  return (
    <html lang="en">
      <body>{children}</body>
    </html>
  );
}
