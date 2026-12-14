const paths = {
  folder: 'M3 7V5a1 1 0 0 1 1-1h5l2 3h9a1 1 0 0 1 1 1v10a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V7Zm0 3h18',
  chat: 'M21 14a4 4 0 0 1-4 4H9l-6 3V7a4 4 0 0 1 4-4h10a4 4 0 0 1 4 4v7ZM8 9h8m-8 4h5',
  plus: 'M12 5v14M5 12h14',
  manage: 'M3 7h4m4 0h10M7 7a2 2 0 1 1 4 0 2 2 0 1 1-4 0ZM3 17h10m4 0h4m-8 0a2 2 0 1 1 4 0 2 2 0 1 1-4 0Z',
  drive: 'M3 14l3-9h12l3 9M3 14h18v5H3zM7 16.5h.1m3 0h.1',
  refresh: 'M20 10a8 8 0 1 0-.8 6M20 5v5h-5',
  archive: 'M3 4h18v5H3zM5 9v11h14V9m-9 4h4',
  help: 'M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0ZM9.5 9a2.6 2.6 0 1 1 4 2.2c-1.2.7-1.5 1-1.5 2.3M12 17h.01',
  close: 'M6 6l12 12M6 18 18 6',
  down: 'm6 9 6 6 6-6',
  data: 'M4 6c0-4 16-4 16 0S4 10 4 6Zm0 0v12c0 4 16 4 16 0V6M4 12c0 4 16 4 16 0',
  table: 'M3 5h18v14H3zM3 10h18M9 10v9m6-9v9M3 14.5h18',
};
export default function SidebarIcon({ name, size = 16 }: { name: keyof typeof paths; size?: number }) {
  return <svg width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor"
    strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
    <path d={paths[name]} />
  </svg>;
}
