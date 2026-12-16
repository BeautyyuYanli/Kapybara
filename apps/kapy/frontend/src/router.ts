/**
 * Vue Router configuration for Kapy's SPA views:
 * - `/` -> redirects to `/channels`
 * - `/channels/:channelId?` -> `ChannelsView`
 * - `/channels/:channelId/machines` -> `MachinesPanel`
 * - `/settings` -> `SettingsView`
 * - `/:pathMatch(.*)*` -> catch-all fallback redirect to `/channels`
 */

import {
  createRouter,
  createWebHistory,
  type Router,
  type RouterHistory,
  type RouteRecordRaw,
} from "vue-router";
import ChannelsView from "./views/ChannelsView.vue";
import MachinesPanel from "./views/MachinesPanel.vue";
import SettingsView from "./views/SettingsView.vue";

export const routes: RouteRecordRaw[] = [
  {
    path: "/",
    redirect: "/channels",
  },
  {
    path: "/channels/:channelId?",
    name: "channels",
    component: ChannelsView,
  },
  {
    path: "/channels/:channelId/machines",
    name: "channel-machines",
    component: MachinesPanel,
  },
  {
    path: "/settings",
    name: "settings",
    component: SettingsView,
  },
  {
    path: "/:pathMatch(.*)*",
    redirect: "/channels",
  },
];

/** Create a router instance; tests may pass `createMemoryHistory()`. */
export function createKapyRouter(history?: RouterHistory): Router {
  return createRouter({
    history: history ?? createWebHistory(),
    routes,
  });
}

export const router = createKapyRouter();
