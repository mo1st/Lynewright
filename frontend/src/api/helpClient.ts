import { apiRequest } from "./client";

export type HelpTopicCard = { id: string; title: string; summary: string; order: number; keywords: string[] };
export type HelpTopic = HelpTopicCard & { body: string };

export const helpApi = {
  topics() { return apiRequest<{ topics: HelpTopicCard[]; message: string }>("/api/help"); },
  topic(id: string) { return apiRequest<HelpTopic>(`/api/help/${encodeURIComponent(id)}`); },
};
