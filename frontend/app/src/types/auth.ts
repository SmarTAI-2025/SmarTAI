export type UserRole = "teacher" | "student" | "admin";

export interface User {
  id: string;
  username: string;
  email: string;
  role: UserRole;
  is_active: boolean;
  is_read_only?: boolean;
  created_at: number;
}

export type LoginRequest = { password: string; account_type?: "student" | "teacher" } & (
  | { login_type?: "username"; username: string; email?: never }
  | { login_type: "email"; email: string; username?: never }
);

export interface EmailRegistrationRequest {
  account_type?: "student" | "teacher";
  username: string;
  email: string;
  password: string;
  invite_code: string;
}

export interface EmailRegistrationResponse {
  status: "verification_required";
  request_id: string;
  expires_in_seconds: number;
  resend_after_seconds: number;
}

export interface EmailRegistrationVerifyResponse {
  account_type?: "student" | "teacher";
  status: "registered" | "already_verified";
  request_id?: string;
}

export interface PasswordResetRequest {
  account_type?: "student" | "teacher";
  email: string;
}

export interface PasswordResetRequestResponse {
  status: "reset_link_requested";
  expires_in_seconds: number;
  resend_after_seconds: number;
}

export interface PasswordResetConfirmResponse {
  account_type?: "student" | "teacher";
  status: "password_reset";
}

export interface AuthResponse {
  token: string;
  user: User;
  user_id?: string;
}

export interface RefreshResponse {
  token: string;
  user?: User;
}

export interface InviteRequest {
  email?: string;
  role: "teacher" | "student";
  course_id?: string | null;
  expires_in_hours?: number;
}

export interface InviteResponse {
  invite_code: string;
  expires_at: number;
}

export interface StatusResponse {
  status: string;
}
