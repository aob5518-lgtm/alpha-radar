// The production proxy sends /api/v1 directly to FastAPI.
export const dynamic = "force-dynamic";
export {
  DELETE,
  GET,
  PATCH,
  POST,
} from "../../v1/event-semi-auto/[[...segments]]/route";
