/**
 * Application entry point bootstrapping the Kapy Vue 3 SPA.
 */
import { createApp } from "vue";
import App from "./App.vue";
import { router } from "./router";
import "./styles/theme.css";

createApp(App).use(router).mount("#app");
