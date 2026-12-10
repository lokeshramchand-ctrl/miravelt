import { requireAdminSession } from "@/lib/dal";
import { adminBackendJson } from "@/lib/backend";
import PageHeader from "@/components/PageHeader";
import Pagination from "@/components/Pagination";
import UsersTable, { type AdminUserSummary } from "./UsersTable";

interface UserList {
  items: AdminUserSummary[];
  page: number;
  page_size: number;
  total: number;
  total_pages: number;
}

export default async function UsersPage(props: PageProps<"/dashboard/users">) {
  const searchParams = await props.searchParams;
  const page = Number(searchParams.page ?? "1") || 1;

  const { accessToken, user } = await requireAdminSession();
  const users = await adminBackendJson<UserList>(accessToken, `/admin/users?page=${page}`);

  return (
    <div>
      <PageHeader title="Users" description={`${users.total} user${users.total === 1 ? "" : "s"} total.`} />
      <UsersTable users={users.items} currentUserId={user.id} />
      <Pagination page={users.page} totalPages={users.total_pages} makeHref={(p) => `/dashboard/users?page=${p}`} />
    </div>
  );
}
