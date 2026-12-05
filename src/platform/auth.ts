import { createContext, useContext } from "react";
export interface AdminSession {
  authenticated: boolean;
  username?: string;
  user_id?: string;
  role?: "owner" | "admin";
  single_owner?: boolean;
  csrf?: string;
  expires?: number;
}
export const AdminContext = createContext(false);
export const useAdmin = () => useContext(AdminContext);
