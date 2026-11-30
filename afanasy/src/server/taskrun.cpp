#include "taskrun.h"
#ifdef LINUX
#include "../image_lab/tile_store.h"
#endif

#include "../libafanasy/blockdata.h"
#include "../libafanasy/environment.h"
#include "../libafanasy/job.h"
#include "../libafanasy/msgqueue.h"
#include "../libafanasy/msgclasses/mctaskpos.h"

#include "afcommon.h"
#include "block.h"
#include "jobaf.h"
#include "renderaf.h"
#include "rendercontainer.h"
#include "monitorcontainer.h"
#include "task.h"

#define AFOUTPUT
#undef AFOUTPUT
#include "../include/macrooutput.h"
#include "../libafanasy/logger.h"

std::string TaskRun::ms_no_name = "no_exec_name";
  
TaskRun::TaskRun( Task * runningTask,
                  af::TaskExec* taskExec,
                  af::TaskProgress * taskProgress,
                  Block * taskBlock,
                  RenderAf * render,
                  MonitorContainer * monitoring
                  ):
   m_task( runningTask),
   m_block( taskBlock),
   m_exec( taskExec),
   m_progress( taskProgress),
   m_tasknum( 0),
   m_hostId( 0),
   m_stopTime( 0),
   m_zombie( false)
{
	AF_DEBUG << "TaskRun::TaskRun: " << m_block->m_job->getName() << "[" << m_block->m_data->getBlockNum() << "][" << m_tasknum << "]:";

   m_progress->percent = -1;
   m_progress->frame = -1;
   m_progress->percentframe = -1;
   m_progress->hostname.clear();
	m_progress->activity.clear();
	m_progress->resources.clear();

	// Skip starting task if executable is not set (multihost task)
	if( m_exec == NULL) return;

	// Let block increase renders counters.
	// Needed to max run tasks per host limit.
	// This block function also adds counts on its job.
	m_block->addSolveCounts(monitoring, m_exec, render);
	//^Multihost task will increase capacity counter itself.

   m_progress->state = AFJOB::STATE_RUNNING_MASK;
   m_progress->starts_count++;
   m_progress->time_start = time( NULL);
   m_progress->last_progress_change = m_progress->time_start;
   m_progress->time_done = m_progress->time_start;
   m_tasknum = m_exec->getTaskNum();
   m_hostId = render->getId();
   m_progress->hostname = render->getName();
	if (m_exec->getServiceType() == "image_tile")
	{
		if (m_exec->getNumber() > 0)
			m_progress->starts_count = m_exec->getNumber();
		else
			m_exec->setNumber(m_progress->starts_count);
		m_exec->joinEnvironment({{"IMAGE_ATTEMPT", std::to_string(m_progress->starts_count)}});
#ifdef LINUX
		static uint64_t dispatchSequence = 0;
		auto key = m_exec->getEnv().find("IMAGE_JOB_KEY");
		if (key != m_exec->getEnv().end())
			image_lab::observe(key->second, m_tasknum, m_progress->starts_count, "dispatched", ++dispatchSequence, 0, render->getName());
#endif
	}
	m_exec->setProgress( m_progress);
   render->setTask( m_exec, monitoring);
   m_task->v_monitor( monitoring );
   m_task->v_store();
   m_task->appendTaskLog( std::string("SESSION #") + af::itos( m_progress->starts_count) + ": Starting on \"" + render->getName() + "\"");
}

TaskRun::~TaskRun()
{
AFINFA("TaskRun:: ~ TaskRun: %s[%d][%d]:", m_block->m_job->getName().c_str(), m_block->m_data->getBlockNum(), m_tasknum)

	if( m_progress->state & AFJOB::STATE_DONE_MASK     ) return;
	if( m_progress->state & AFJOB::STATE_ERROR_MASK    ) return;
	if( m_progress->state & AFJOB::STATE_SKIPPED_MASK  ) return;
	if( m_progress->state & AFJOB::STATE_SUSPENDED_MASK) return;

   m_progress->state = AFJOB::STATE_READY_MASK;
}

void TaskRun::update(const af::MCTaskUp& taskup, RenderContainer * renders, MonitorContainer * monitoring, bool & o_error_host)
{
	if( m_zombie )
	{
		AF_ERR << "task is zombie: " << m_tasknum;
		return;
	}
	if( taskup.getClientId() != m_hostId)
	{
		AF_ERR << "taskup.getClientId() != hostId (" << taskup.getClientId() << " != " << m_hostId << ")";
		return;
	}
	if((m_progress->state & AFJOB::STATE_RUNNING_MASK) == false)
	{
		AF_ERR << m_block->m_job->getName() << "[" << m_block->m_data->getBlockNum() << "][" << m_tasknum << "] task is not running.";
		return;
	}
	if( NULL == m_exec)
	{
		AF_ERR << m_block->m_job->getName() << "[" << m_block->m_data->getBlockNum() << "][" << m_tasknum << "] Task executable is NULL.";
		return;
	}
	
	if (m_exec->getServiceType() == "image_tile" && taskup.getNumber() != m_exec->getNumber())
		return;

	m_progress->time_done = time( NULL);
	if (taskup.hasActivity() ) m_progress->activity  = taskup.getActivity();
	if (taskup.hasResources()) m_progress->resources = taskup.getResources();
	
	std::string message;
	
	switch ( taskup.getStatus())
	{
	case af::TaskExec::UPWarning:
		if( false == (m_progress->state & AFJOB::STATE_WARNING_MASK))
		{
			m_progress->state = m_progress->state | AFJOB::STATE_WARNING_MASK;
			m_task->v_store();
		}
	case af::TaskExec::UPPercent:
	{
		if (taskup.hasProgressChanged())
			m_progress->last_progress_change = m_progress->time_done;
		m_progress->percent      = taskup.getPercent();
		m_progress->frame        = taskup.getFrame();
		m_progress->percentframe = taskup.getPercentFrame();
		m_task->v_monitor( monitoring );
	}
	case af::TaskExec::UPStarted:
	case af::TaskExec::UPNULL:
	case af::TaskExec::UPNoTaskRunning:
	case af::TaskExec::UPNoJob:
	case af::TaskExec::UPLAST:
	{
		return;
	}
	case af::TaskExec::UPFinishedParserSuccess:
		if( message.empty())
		{
			message = "Parser finished success.";
			m_progress->state = m_progress->state | AFJOB::STATE_PARSERSUCCESS_MASK;
		}
	case af::TaskExec::UPFinishedFailedPost:
		if( message.empty())
		{
			message = "Finished, but post failed.";
			m_progress->state = m_progress->state | AFJOB::STATE_FAILEDPOST_MASK;
		}
	case af::TaskExec::UPSkip:
		if( message.empty())
		{
			message = "Skipped by service on render.";
			m_progress->state = m_progress->state | AFJOB::STATE_SKIPPED_MASK;
		}
	case af::TaskExec::UPFinishedSuccess:
	{
		if( message.empty())
		{
			message = "Finished success.";
		}

		// Check minimum running time:
		// It should be checked only if task
		// UPFinishedSuccess (finished itself with a good exit status), or
		// UPFinishedFailedPost (finished itself with a good exit status, but post task command was failed).
		// And this check definitely should be skipped in UPSkip (when user skipped running task).
		// Also it should be skipped on UPFinishedParserSuccess, as in parser we already made a decision that render was good.
		if ((m_stopTime == 0) && (m_block->m_data->getTaskMinRunTime() > 0))
		{
			if ((taskup.getStatus() == af::TaskExec::UPFinishedSuccess) ||
				(taskup.getStatus() == af::TaskExec::UPFinishedFailedPost))
			{
				int run_time = m_progress->time_done - m_progress->time_start;
				if (run_time < m_block->m_data->getTaskMinRunTime())
				{
					m_progress->state = m_progress->state | AFJOB::STATE_ERROR_MASK;
					m_progress->errors_count++;
					message = "Task running time (" + af::itos(run_time) + "s) is less than a minimum (" + af::itos(m_block->m_data->getTaskMinRunTime()) + "s)";
					finish(message, renders, monitoring);
					o_error_host = true;
					break;
				}
			}
		}

#ifdef LINUX
		if (m_exec->getServiceType() == "image_tile")
		{
			try
			{
				const std::string dir = image_lab::jobDirectory(m_exec->getEnv().at("IMAGE_JOB_KEY"));
				if (taskup.getStatus() != af::TaskExec::UPFinishedSuccess)
					throw std::runtime_error("worker did not report a successful calculation");
				const char *testTile = std::getenv("IMAGE_LAB_TEST_CRASH_TILE");
				if (testTile && std::to_string(m_tasknum)==testTile)
					image_lab::crashCheckpoint("before-confirm");
				image_lab::commit(dir, m_tasknum, m_exec->getNumber());
				image_lab::observe(m_exec->getEnv().at("IMAGE_JOB_KEY"), m_tasknum, m_exec->getNumber(), "committed");
			}
			catch (const std::exception &e)
			{
				auto key = m_exec->getEnv().find("IMAGE_JOB_KEY");
				if (key != m_exec->getEnv().end())
					image_lab::observe(key->second, m_tasknum, m_exec->getNumber(), "commit_failed");
				m_progress->state |= AFJOB::STATE_ERROR_MASK;
				++m_progress->errors_count;
				finish(std::string("Tile commit failed: ") + e.what(), renders, monitoring);
				break;
			}
		}
#endif
		m_progress->state = m_progress->state | AFJOB::STATE_DONE_MASK;
		finish( message, renders, monitoring);
		break;
	}
   case af::TaskExec::UPFailedToStart: if( message.size() == 0) message = "Failed to start.";
   case af::TaskExec::UPFinishedKilled: if( message.size() == 0) message = "Killed.";
   case af::TaskExec::UPFinishedParserError:
      if( message.size() == 0)
      {
         message = "Parser error.";
         m_progress->state = m_progress->state | AFJOB::STATE_PARSERERROR_MASK;
      }
	case af::TaskExec::UPFinishedParserFatalError:
		if (message.size() == 0)
		{
			message = "Parser fatal error.";
			m_progress->state = m_progress->state | AFJOB::STATE_PARSERFATALERROR_MASK;
		}
   case af::TaskExec::UPFinishedParserBadResult:
      if( message.size() == 0)
      {
         message = "Parser bad result.";
         m_progress->state = m_progress->state | AFJOB::STATE_PARSERBADRESULT_MASK;
      }
   case af::TaskExec::UPBadRenderedFiles:
      if( message.size() == 0)
      {
         message = "Bad rendered files.";
         m_progress->state = m_progress->state | AFJOB::STATE_BADRENDEREDFILES_MASK;
      }
   case af::TaskExec::UPFinishedError:
   {
      if( message.size() == 0) message = "Finished error.";
      if( m_stopTime )
      {
         // Task was asked to be stopped before (skipped, restarted, ejected)
         finish("Stopped.", renders, monitoring);
      }
      else
      {
         #ifdef LINUX
         if (m_exec->getServiceType() == "image_tile") {
             auto key = m_exec->getEnv().find("IMAGE_JOB_KEY");
             if (key != m_exec->getEnv().end())
                 image_lab::observe(key->second, m_tasknum, m_exec->getNumber(),
                     taskup.getStatus() == af::TaskExec::UPFinishedKilled ? "killed" : "failed");
         }
#endif
         // Task stop was not planned, it is an error in any case
         m_progress->state = m_progress->state | AFJOB::STATE_ERROR_MASK;
         // Increment number of errors before Finish provedure
         m_progress->errors_count++;
         // In Finish procedure task updates it's progress database (and write there new number of errors)
         finish( message, renders, monitoring);
         o_error_host = true;
      }
      break;
   }
   case af::TaskExec::UPEject:
   {
		stop("Host owner ejected.", renders, monitoring);
		break;
   }
   case af::TaskExec::UPRenderDeregister:
   {
      finish("Finished - render deregistered.", renders, monitoring);
      break;
   }
   case af::TaskExec::UPRenderExit:
   {
      finish("Finished - render exit.", renders, monitoring);
      break;
   }
   case af::TaskExec::UPRenderZombie:
   {
      finish("Finished - render zombie.", renders, monitoring);
      break;
   }
   default:
      AFERRAR("TaskRun::update: Unknown task update status = %d", taskup.getStatus())
   }
}

bool TaskRun::refresh( time_t currentTime, RenderContainer * renders, MonitorContainer * monitoring, int & errorHostId)
{
	if( m_zombie ) return false;
	
	if( NULL == m_exec)
	{
		AF_ERR << "TaskRun::refresh: " << m_block->m_job->getName() << "["
		       << m_block->m_data->getBlockNum() << "][" << m_tasknum
		       << "] Task executable is NULL.";
		return false;
	}
	//printf("TaskRun::refresh: %s[%d][%d]\n", block->job->getName().toUtf8().data(), block->data->getBlockNum(), tasknum);
	bool changed = false;

	// Next checks not needed it the task is stopping:
	if (m_stopTime)
		return changed;
	
	// Max running time check:
	if ((m_block->m_data->getTaskMaxRunTime() != 0) && // ( If TasksMaxRunTime == 0 it is "infinite" )
		(currentTime - m_progress->time_start > m_block->m_data->getTaskMaxRunTime()))
	{
		m_progress->state = m_progress->state | AFJOB::STATE_ERROR_MASK;
		m_progress->errors_count++;
		stop("Task maximum run time reached.", renders, monitoring);
		errorHostId = m_hostId;
	}

	// Tasks progress change timeout:
	int timeout = m_block->m_data->getTaskProgressChangeTimeout();
	int no_progress_for = currentTime - m_progress->last_progress_change;
	if ((timeout > 0 ) && (no_progress_for > timeout))
	{
		m_progress->state = m_progress->state | AFJOB::STATE_ERROR_MASK;
		m_progress->errors_count++;
		stop("Task run time without progress reached (no progress for " + af::itos(no_progress_for) + "s).", renders, monitoring);
		errorHostId = m_hostId;
	}

	return changed;
}

void TaskRun::stop(const std::string & message, RenderContainer * renders, MonitorContainer * monitoring, uint32_t i_state)
{
//printf("TaskRun::stop: %s[%d][%d] HostID=%d: %s\n", m_block->m_job->getName().c_str(), m_block->m_data->getBlockNum(), m_tasknum, m_hostId, message.c_str());
   if( m_zombie ) return;
   if( m_stopTime ) return;
   if( NULL == m_exec)
   {
      AFERRAR("TaskRun::stop: %s[%d][%d] Task executable is NULL.", m_block->m_job->getName().c_str(), m_block->m_data->getBlockNum(), m_tasknum)
      return;
   }

	if (i_state)
	{
		// Set new task state if provided (non zero)
		m_progress->state |= i_state;
	}

   m_stopTime = time( NULL);

   if( m_hostId != 0 )
   {
      RenderContainerIt rendersIt( renders);
      RenderAf * render = rendersIt.getRender( m_hostId);
      if( render ) render->stopTask( m_exec);
   }

   m_task->appendTaskLog(message);
}

void TaskRun::finish( const std::string & message, RenderContainer * renders, MonitorContainer * monitoring)
{
	if( m_zombie ) return;

	m_stopTime = 0;
	m_progress->state = m_progress->state & (~AFJOB::STATE_RUNNING_MASK);
	m_progress->activity.clear();

	if((m_hostId != 0) && m_exec)
	{
		RenderContainerIt rendersIt( renders);
		RenderAf * render = rendersIt.getRender( m_hostId);
		if( render )
		{
			render->taskFinished(m_exec, m_progress->state, monitoring);
			m_block->remSolveCounts(monitoring, m_exec, render);
		}

	  	// Write database for statistics:
		AFCommon::DBAddTask( m_exec, m_progress, m_block->m_job, render);

		// Delete task executable:
		delete m_exec;
		m_exec = NULL;
   }

   m_task->v_monitor( monitoring );
   m_task->v_store();

	m_task->appendTaskLog(message);
	m_zombie = true;
}

int TaskRun::v_getRunningRenderID( std::string & o_error) const
{
	if( NULL == m_exec)
	{
		o_error = "Not started.";
		return 0;
	}

	if( m_hostId > 0 )
	{
		return m_hostId;
	}

	o_error = "Zero render ID.";
	return 0;
}

int TaskRun::calcWeight() const
{
   int weight = sizeof( TaskRun);
   if( m_exec) weight += m_exec->calcWeight();
   return weight;
}
