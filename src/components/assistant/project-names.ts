import type {Project} from './api';

export function displayProjectName(project: Project, projects: Project[]): string {
  if (!projects.some(item => item.id !== project.id && item.name === project.name)) return project.name;
  const prefix = project.id.slice(0, 8);
  const suffix = projects.some(item => item.id !== project.id && item.id.startsWith(prefix)) ? project.id : prefix;
  return `${project.name} · ${suffix}`;
}
