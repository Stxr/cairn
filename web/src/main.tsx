import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { configResponsive } from "ahooks";
import App from "./App";
import "./index.css";

configResponsive({
  xs: 0,
  sm: 640,
  md: 768,
  lg: 1024,
  xl: 1280,
  "2xl": 1536,
});

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <App />
  </StrictMode>
);
