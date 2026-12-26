/**
 * Vue Router configuration for Kapy's productized SPA views (Design 02 §2):
 * - `/` -> redirects to `/rooms`
 * - `/rooms/:roomId?` -> `RoomsView`
 * - `/rooms/:roomId/machines` -> `MachinesPanel`
 * - `/settings` -> `SettingsView`
 */

import {
  createRouter,
  createWebHistory,
  type Router,
  type RouterHistory,
  type RouteRecordRaw,
} from "vue-router";
import MachinesPanel from "./views/MachinesPanel.vue";
import RoomsView from "./views/RoomsView.vue";
import SettingsView from "./views/SettingsView.vue";

export const routes: RouteRecordRaw[] = [
  {
    path: "/",
    redirect: "/rooms",
  },
  {
    path: "/rooms/:roomId?",
    name: "rooms",
    component: RoomsView,
  },
  {
    path: "/rooms/:roomId/machines",
    name: "room-machines",
    component: MachinesPanel,
  },
  {
    path: "/settings",
    name: "settings",
    component: SettingsView,
  },
  {
    path: "/:pathMatch(.*)*",
    redirect: "/rooms",
  },
];

export function createKapyRouter(history?: RouterHistory): Router {
  return createRouter({
    history: history ?? createWebHistory(),
    routes,
  });
}

export const router = createKapyRouter();
