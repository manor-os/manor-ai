export const WELCOME_BUSINESSES = ["food", "ecommerce", "creator", "local"] as const;
export type WelcomeBusiness = (typeof WELCOME_BUSINESSES)[number];
